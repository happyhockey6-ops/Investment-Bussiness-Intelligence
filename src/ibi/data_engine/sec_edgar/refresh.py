"""Refresh the active tracked universe and record durable per-company outcomes."""

import argparse
import json
import math
import signal
import sys
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from threading import current_thread, main_thread
from time import monotonic
from unicodedata import category

from sqlalchemy import func, or_, select

from ibi.config import get_settings
from ibi.core.maintenance import maintenance
from ibi.data_engine.sec_edgar.client import SecHttpClient, SecHttpClientConfig
from ibi.data_engine.sec_edgar.fixed_universe import FixedUniverseEntity
from ibi.data_engine.sec_edgar.ingest import IngestResult, run_ingestion
from ibi.db.base import get_session_factory, session_scope
from ibi.db.models import (
    RefreshItemRecord,
    RefreshMetricCheckRecord,
    RefreshRunRecord,
    TrackedCompanyRecord,
)
from ibi.financial_engine import results_store
from ibi.logging import configure_logging, get_logger, log_context
from ibi.universe import resolve_tracked

logger = get_logger(__name__)
_ABORT_RATE = "rate_limited_aborted"
_ABORT_RUNTIME = "runtime_exceeded"
_TRANSIENT = {"rate_limited", "upstream_unavailable"}
_ERRORS = {
    "MalformedSecPayloadError": "malformed_payload",
    "FormTypeMismatchError": "malformed_payload",
    "DuplicateFactConflict": "fact_conflict",
    "RawSnapshotWriteError": "snapshot_write",
    "UnsafeArchiveError": "baseline_unsafe",
    "IncompleteRead": "upstream_unavailable",
    "ConnectionResetError": "upstream_unavailable",
}
_SUMMARIES = {
    "rate_limited": "SEC retries exhausted after rate limiting",
    "upstream_unavailable": "SEC retries exhausted after upstream or network failures",
    "malformed_payload": "SEC response failed payload validation",
    "fact_conflict": "SEC facts conflict with stored evidence",
    "snapshot_write": "Could not write the SEC archive",
    "baseline_unsafe": "SEC archive destination is unsafe",
    "metrics": "Metric generation failed",
    "internal": "Refresh operation failed",
    "interrupted": "Refresh was interrupted",
    _ABORT_RATE: "Company deferred by SEC circuit breaker",
    _ABORT_RUNTIME: "Company deferred by refresh runtime budget",
}


def _safe(value, limit):
    return "".join(char for char in value if category(char) not in {"Cc", "Cf"})[:limit]


def _companies(session, only):
    if only is not None:
        rows = [resolve_tracked(session, only)]
    else:
        rows = session.scalars(
            select(TrackedCompanyRecord)
            .where(TrackedCompanyRecord.active)
            .order_by(TrackedCompanyRecord.cik)
        )
    return [FixedUniverseEntity(r.cik, r.entity_id, r.name, r.ticker) for r in rows]


def _category(result):
    if result.retry_exhausted:
        return "rate_limited" if result.last_http_status == 429 else "upstream_unavailable"
    if result.failure_stage == "metrics":
        return "metrics"
    return _ERRORS.get(result.error_type, "internal")


class RefreshInterrupted(BaseException):
    """SIGTERM interrupted the refresh."""


@contextmanager
def _termination_handler():
    if current_thread() is not main_thread():
        yield
        return

    def terminate(signum, frame):
        raise RefreshInterrupted("SEC refresh interrupted by SIGTERM")

    previous = signal.signal(signal.SIGTERM, terminate)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _copy_snapshots(item, snapshots, *, rolled_back=False):
    for label in ("submissions", "companyfacts"):
        snap = snapshots.get(label)
        setattr(item, f"{label}_disposition", snap.disposition if snap else "not_fetched")
        setattr(item, f"{label}_sha256", snap.sha256 if snap else None)
        document_id = (
            snap.source_document_id
            if snap and (not rolled_back or snap.disposition == "unchanged")
            else None
        )
        setattr(item, f"{label}_source_document_id", document_id)


def _start_item(session, run_id, company):
    session.add(
        RefreshItemRecord(
            run_id=run_id,
            cik=company.cik,
            entity_id=company.entity_id,
            ticker=company.ticker,
            status="running",
            metrics_status="pending",
            started_at=datetime.now(UTC),
            submissions_disposition="not_fetched",
            companyfacts_disposition="not_fetched",
            filings_written=0,
            facts_written=0,
        )
    )


def _find_item(session, run_id, cik):
    return session.scalar(
        select(RefreshItemRecord).where(
            RefreshItemRecord.run_id == run_id, RefreshItemRecord.cik == cik
        )
    )


def _stage_item(session, run_id, cik, result):
    item = _find_item(session, run_id, cik)
    changed = any(
        snap.disposition in {"archived", "baseline_unusable"} for snap in result.snapshots.values()
    )
    item.status = "changed" if changed else "unchanged"
    item.metrics_status = "pending"
    # The CHECK requires a timestamp as soon as financial staging completes.
    # Finalization replaces it with the completion time of the metric phase.
    item.finished_at = datetime.now(UTC)
    _copy_snapshots(item, result.snapshots)
    item.filings_written = result.filings_written
    item.facts_written = result.facts_written


def _verified_metrics(session, entity_id):
    """Read the latest successful audit for each metric under the entity lock."""
    watermarks = results_store.entity_input_watermarks(session, entity_id)
    versions = results_store.VersionPair("1", "1")
    check = RefreshMetricCheckRecord
    latest = (
        select(func.max(check.id))
        .join(RefreshItemRecord)
        .where(
            RefreshItemRecord.entity_id == entity_id,
            RefreshItemRecord.status.in_(("changed", "unchanged")),
            RefreshItemRecord.metrics_status.in_(("built", "skipped_unchanged")),
            RefreshItemRecord.finished_at.is_not(None),
            RefreshItemRecord.duration_ms.is_not(None),
        )
        .group_by(check.metric_id)
    )
    checks = session.scalars(select(check).where(check.id.in_(latest)))
    return {
        check.metric_id
        for check in checks
        if all(
            observed >= current
            for observed, current in zip(
                (check.fact_watermark, check.filing_watermark, check.quarantine_watermark),
                watermarks,
                strict=True,
            )
        )
        and check.policy_manifest_hash
        == results_store.policy_manifest_hash(check.metric_id, versions)
    }


def _stage_metrics(session, run_id, cik, checks):
    item = _find_item(session, run_id, cik)
    session.add_all(
        RefreshMetricCheckRecord(item_id=item.id, metric_id=metric, **asdict(check))
        for metric, check in checks.items()
    )
    item.metrics_status = (
        "built"
        if any(check.outcome in {"created", "unchanged"} for check in checks.values())
        else "skipped_unchanged"
    )


def _finalize_item(session, run_id, company, result, reason, duration_ms, attempts):
    item = _find_item(session, run_id, company.cik)
    if reason is not None:
        if item.status == "running":
            _copy_snapshots(item, result.snapshots, rolled_back=True)
        item.status = "failed"
        item.failure_stage = result.failure_stage
        item.error_category = reason
        item.error_type = _safe(result.error_type, 100) if result.error_type else None
        item.error_summary = _safe(_SUMMARIES[reason], 300)
        if item.metrics_status == "pending":
            item.metrics_status = "failed" if result.metrics_status == "failed" else "not_requested"
    item.finished_at = datetime.now(UTC)
    item.duration_ms = duration_ms
    session.get(RefreshRunRecord, run_id).http_attempts = attempts
    return item.status


def _interrupt_item(item, now, snapshots=None):
    running = item.status == "running"
    if running:
        if snapshots is not None:
            _copy_snapshots(item, snapshots, rolled_back=True)
        item.status = "interrupted"
        item.error_category = "interrupted"
        item.error_summary = _SUMMARIES["interrupted"]
    if item.metrics_status == "pending":
        item.metrics_status = "interrupted"
    if running or item.metrics_status == "interrupted":
        item.finished_at = now
        started = item.started_at
        if started.tzinfo is None:  # SQLite stores the UTC timestamp without an offset.
            started = started.replace(tzinfo=UTC)
        item.duration_ms = max(0, int((now - started).total_seconds() * 1000))


def _count_items(session, run):
    item = RefreshItemRecord
    counts = dict(
        session.execute(
            select(item.status, func.count()).where(item.run_id == run.id).group_by(item.status)
        ).all()
    )
    for status in ("changed", "unchanged", "failed", "interrupted"):
        setattr(run, f"companies_{status}", counts.get(status, 0))
    run.companies_total = sum(counts.values())


def _reconcile(session, now):
    item = RefreshItemRecord
    for run in session.scalars(
        select(RefreshRunRecord).where(RefreshRunRecord.status == "running")
    ):
        unfinished = session.scalars(
            select(item).where(
                item.run_id == run.id,
                or_(item.status == "running", item.metrics_status == "pending"),
            )
        )
        for row in unfinished:
            _interrupt_item(row, now)
        _count_items(session, run)
        run.status = "abandoned"
        run.finished_at = now
        run.abort_reason = "interrupted"


def refresh_run_complete(session, run_id: int) -> bool:
    """Report whether a run can be presented as a complete refresh history."""
    run, item = RefreshRunRecord, RefreshItemRecord
    item_count = select(func.count()).where(item.run_id == run_id).scalar_subquery()
    unfinished = (
        select(item.id)
        .where(
            item.run_id == run_id,
            or_(
                item.status.in_(("running", "interrupted")),
                item.metrics_status.in_(("pending", "interrupted")),
            ),
        )
        .exists()
    )
    return (
        session.scalar(
            select(run.id).where(
                run.id == run_id,
                run.status.in_(("succeeded", "partial")),
                run.companies_total == run.companies_planned,
                run.companies_total == item_count,
                run.abort_reason.is_(None),
                ~unfinished,
            )
        )
        is not None
    )


def _finish_run(session, run, abort, attempts, *, failed=False):
    _count_items(session, run)
    successful = run.companies_changed + run.companies_unchanged
    if failed:
        run.status = "failed"
    elif (
        abort is None
        and run.companies_total == run.companies_planned
        and successful == run.companies_planned
    ):
        run.status = "succeeded"
    else:
        run.status = "partial" if successful else "failed"
    run.finished_at = datetime.now(UTC)
    run.abort_reason = abort
    run.http_attempts = attempts
    return {
        key: getattr(run, key)
        for key in (
            "status",
            "abort_reason",
            "companies_planned",
            "companies_total",
            "companies_changed",
            "companies_unchanged",
            "companies_failed",
            "companies_interrupted",
            "http_attempts",
        )
    }


def _log(kind, **values):
    logger.info("%s", json.dumps(values), extra=log_context(operation=f"sec_refresh.{kind}"))


def _run(settings, companies, args, clock):
    run_id = None
    client = None
    company = None
    snapshots = {}
    abort = None
    consecutive = 0
    try:
        with session_scope(settings) as session:
            now = datetime.now(UTC)
            _reconcile(session, now)
            run = RefreshRunRecord(
                started_at=now,
                status="running",
                trigger=args.trigger,
                companies_planned=len(companies),
            )
            session.add(run)
            session.flush()
            run_id = run.id

        deadline = clock() + args.max_runtime
        if companies:
            client = SecHttpClient(SecHttpClientConfig(settings.require_sec_user_agent()))
        for company in companies:
            snapshots = {}
            tick = clock()
            with session_scope(settings) as session:
                _start_item(session, run_id, company)
            if abort is None and tick >= deadline:
                abort = _ABORT_RUNTIME
            if abort:
                result = IngestResult(company.entity_id)
                reason = abort
            else:
                result = run_ingestion(
                    settings,
                    companies=[company],
                    client=client,
                    skip_unchanged=True,
                    build_metrics=True,
                    snapshot_outcomes=snapshots,
                    metric_verifier=_verified_metrics,
                    on_metrics=lambda session, checks, cik=company.cik: _stage_metrics(
                        session, run_id, cik, checks
                    ),
                    on_staged=lambda session, staged, cik=company.cik: _stage_item(
                        session, run_id, cik, staged
                    ),
                ).results[0]
                reason = _category(result) if result.status == "failed" else None
                exhausted = result.retry_exhausted and reason in _TRANSIENT
                consecutive = consecutive + 1 if exhausted else 0
                if consecutive >= 3 or (reason and (result.max_retry_after or 0) >= 60):
                    abort = _ABORT_RATE
            with session_scope(settings) as session:
                status = _finalize_item(
                    session,
                    run_id,
                    company,
                    result,
                    reason,
                    int((clock() - tick) * 1000),
                    client.http_attempts,
                )
            _log("item", run_id=run_id, cik=company.cik, status=status, error_category=reason)
        with session_scope(settings) as session:
            values = _finish_run(
                session,
                session.get(RefreshRunRecord, run_id),
                abort,
                client.http_attempts if client else 0,
            )
    except BaseException as error:
        interrupted = not isinstance(error, Exception) or isinstance(
            error, (MemoryError, InterruptedError)
        )
        reason = "interrupted" if interrupted else "internal"
        values = None
        if run_id is not None:
            with session_scope(settings) as session:
                run = session.get(RefreshRunRecord, run_id)
                if run is not None:
                    item = _find_item(session, run_id, company.cik) if company else None
                    if item is not None and item.metrics_status == "pending":
                        _interrupt_item(item, datetime.now(UTC), snapshots)
                        _log(
                            "item",
                            run_id=run_id,
                            cik=item.cik,
                            status=item.status,
                            error_category=reason,
                        )
                    values = _finish_run(
                        session, run, reason, client.http_attempts if client else 0, failed=True
                    )
        if values is not None:
            _log("run", run_id=run_id, **values)
        if interrupted:
            raise
        logger.error("Could not complete SEC refresh audit")
        return 1

    _log("run", run_id=run_id, **values)
    return 0 if values["status"] == "succeeded" else 1


def _seconds(value):
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0:
        raise argparse.ArgumentTypeError("expected finite nonnegative seconds")
    return parsed


def main(argv=None, *, clock=monotonic):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trigger", choices=("manual", "scheduled"), default="manual")
    parser.add_argument("--only")
    parser.add_argument("--lock-timeout", type=_seconds, default=1800)
    parser.add_argument("--max-runtime", type=_seconds, default=1800)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.dry_run:
            with get_session_factory()() as session:
                for company in _companies(session, args.only):
                    print(company.entity_id, json.dumps(company.ticker))
            return 0
        with _termination_handler(), ExitStack() as lock:
            try:
                lock.enter_context(maintenance(timeout=args.lock_timeout))
            except TimeoutError:
                print("Refresh maintenance lock busy", file=sys.stderr)
                return 75
            settings = get_settings()
            with get_session_factory(settings)() as session:
                companies = _companies(session, args.only)
            return _run(settings, companies, args, clock)
    except (MemoryError, InterruptedError):
        raise
    except ValueError as error:
        print(_safe(str(error), 300), file=sys.stderr)
        return 2
    except Exception:
        logger.error("Could not complete SEC refresh audit")
        return 1


if __name__ == "__main__":
    settings = get_settings()
    configure_logging(level=settings.log_level, fmt=settings.log_format)
    sys.exit(main())
