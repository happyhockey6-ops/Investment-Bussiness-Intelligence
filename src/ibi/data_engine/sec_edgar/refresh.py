"""Refresh the active tracked universe and record durable per-company outcomes."""

import argparse
import json
import math
import sys
from contextlib import ExitStack
from datetime import UTC, datetime
from time import monotonic
from unicodedata import category

from sqlalchemy import select, update

from ibi.config import get_settings
from ibi.core.maintenance import maintenance
from ibi.data_engine.sec_edgar.client import SecHttpClient, SecHttpClientConfig
from ibi.data_engine.sec_edgar.fixed_universe import FixedUniverseEntity
from ibi.data_engine.sec_edgar.ingest import IngestResult, run_ingestion
from ibi.db.base import get_session_factory, session_scope
from ibi.db.models import RefreshItemRecord, RefreshRunRecord, TrackedCompanyRecord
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


def _record(settings, run_id, company, result, reason, start, duration_ms, attempts):
    status = "failed"
    if reason is None:
        changed = any(
            snap.disposition in {"archived", "baseline_unusable"}
            for snap in result.snapshots.values()
        )
        status = "changed" if changed else "unchanged"
    metrics = {"failed": "failed", "success": "skipped_unchanged"}.get(
        result.metrics_status, "not_requested"
    )
    if result.metric_builds:
        metrics = "built"
    item = RefreshItemRecord(
        run_id=run_id,
        cik=company.cik,
        entity_id=company.entity_id,
        ticker=company.ticker,
        status=status,
        failure_stage=result.failure_stage,
        error_category=reason,
        error_type=_safe(result.error_type, 100) if result.error_type else None,
        error_summary=_safe(_SUMMARIES[reason], 300) if reason else None,
        filings_written=result.filings_written,
        facts_written=result.facts_written,
        metrics_status=metrics,
        started_at=start,
        finished_at=datetime.now(UTC),
        duration_ms=duration_ms,
    )
    for label in ("submissions", "companyfacts"):
        snap = result.snapshots.get(label)
        setattr(item, f"{label}_disposition", snap.disposition if snap else "not_fetched")
        setattr(item, f"{label}_sha256", snap.sha256 if snap else None)
        setattr(item, f"{label}_source_document_id", snap.source_document_id if snap else None)
    with session_scope(settings) as session:
        session.add(item)
        run = session.get(RefreshRunRecord, run_id)
        run.companies_total += 1
        counter = f"companies_{status}"
        setattr(run, counter, getattr(run, counter) + 1)
        run.http_attempts = attempts
    _log("item", run_id=run_id, cik=company.cik, status=status, error_category=reason)


def _log(kind, **values):
    logger.info("%s", json.dumps(values), extra=log_context(operation=f"sec_refresh.{kind}"))


def _run(settings, companies, args, clock):
    with session_scope(settings) as session:
        now = datetime.now(UTC)
        session.execute(
            update(RefreshRunRecord)
            .where(RefreshRunRecord.status == "running")
            .values(status="abandoned", finished_at=now)
        )
        run = RefreshRunRecord(started_at=now, status="running", trigger=args.trigger)
        session.add(run)
        session.flush()
        run_id = run.id

    client = None
    abort = None
    consecutive = 0
    orchestrator_failed = False
    try:
        deadline = clock() + args.max_runtime
        if companies:
            client = SecHttpClient(SecHttpClientConfig(settings.require_sec_user_agent()))
        for company in companies:
            started = datetime.now(UTC)
            tick = clock()
            if abort is None and tick >= deadline:
                abort = _ABORT_RUNTIME
            fatal = None
            snapshots = {}
            if abort:
                result = IngestResult(company.entity_id)
                reason = abort
            else:
                try:
                    result = run_ingestion(
                        settings,
                        companies=[company],
                        client=client,
                        skip_unchanged=True,
                        build_metrics=True,
                        snapshot_outcomes=snapshots,
                    ).results[0]
                except (MemoryError, InterruptedError) as error:
                    fatal = error
                    result = IngestResult(
                        company.entity_id, error_type=type(error).__name__, snapshots=snapshots
                    )
                    reason = "internal"
                else:
                    reason = _category(result) if result.status == "failed" else None
                    exhausted = result.retry_exhausted and reason in _TRANSIENT
                    consecutive = consecutive + 1 if exhausted else 0
                    if consecutive >= 3 or (reason and (result.max_retry_after or 0) >= 60):
                        abort = _ABORT_RATE
            _record(
                settings,
                run_id,
                company,
                result,
                reason,
                started,
                int((clock() - tick) * 1000),
                client.http_attempts,
            )
            if fatal is not None:
                raise fatal
    except (MemoryError, InterruptedError):
        orchestrator_failed = True
        raise
    except Exception:
        orchestrator_failed = True
    finally:
        with session_scope(settings) as session:
            run = session.get(RefreshRunRecord, run_id)
            if orchestrator_failed:
                run.status = "failed"
            elif not run.companies_failed:
                run.status = "succeeded"
            else:
                run.status = "partial" if run.companies_failed < run.companies_total else "failed"
            run.finished_at = datetime.now(UTC)
            run.abort_reason = abort or ("internal" if orchestrator_failed else None)
            run.http_attempts = client.http_attempts if client else 0
            values = {
                key: getattr(run, key)
                for key in (
                    "status",
                    "abort_reason",
                    "companies_total",
                    "companies_changed",
                    "companies_unchanged",
                    "companies_failed",
                    "http_attempts",
                )
            }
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
        with ExitStack() as lock:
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
