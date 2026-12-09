"""Exercise refresh through the real client against an offline HTTP transport."""

import json
import signal
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime
from email.message import Message
from functools import partial
from io import BytesIO
from threading import Event
from types import SimpleNamespace
from urllib.response import addinfourl

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from ibi.config import get_settings
from ibi.data_engine.sec_edgar import client, ingest, pacing, refresh
from ibi.db.locks import entity_lock_key
from ibi.db.models import (
    FilingRecord,
    FinancialDataPointRecord,
    MetricGenerationRecord,
    RefreshItemRecord,
    RefreshMetricCheckRecord,
    RefreshRunRecord,
    SourceDocumentRecord,
)
from tests.integration.test_sec_edgar_integrity import COMPANIES, documents
from tests.integration.test_security_listings import all_rows, payload
from tests.integration.test_security_listings import database as database
from tests.integration.test_security_listings import refresh as listings_refresh
from tests.integration.test_tracked_universe import engine as engine
from tests.unit.data_engine.test_sec_pacing import Clock, within_limit

_URLOPEN = urllib.request.OpenerDirector.open
SECRET = "refresh-secret-sentinel-1082"


@pytest.fixture
def harness(database, engine, monkeypatch):
    from ibi import universe

    monkeypatch.setattr(refresh, "maintenance", universe.maintenance)
    monkeypatch.setenv("IBI_RAW_DATA_DIR", str(database[2]))
    monkeypatch.setenv("IBI_SEC_USER_AGENT", f"{SECRET} tests@example.com")
    get_settings.cache_clear()
    listings_refresh(database, payload([[n, f"Company {n}", f"C{n}", "NYSE"] for n in range(1, 7)]))
    clock = Clock()
    pacer = partial(pacing.RequestPacer, clock_ns=clock.read, sleep=clock.sleep)
    monkeypatch.setattr(pacing, "DEFAULT_PACER", pacer())
    monkeypatch.setattr(pacing, "RequestPacer", pacer)
    monkeypatch.setattr(client, "time", SimpleNamespace(sleep=clock.sleep))
    bodies = {n: documents(COMPANIES[0]) for n in range(1, 7)}
    for n, pair in bodies.items():
        accession = f"{n:010d}-24-000001"
        pair["submissions"]["filings"]["recent"]["accessionNumber"] = [accession]
        for tag in pair["companyfacts"]["facts"]["us-gaap"].values():
            tag["units"]["USD"][0]["accn"] = accession
    events, failures = [], {}

    def exchange(self, http_class, request, **kwargs):
        events.append((clock.read(), request.full_url))
        cik = int(request.full_url.rsplit("CIK", 1)[1].split(".")[0])
        label = "companyfacts" if "/companyfacts/" in request.full_url else "submissions"
        status, delay = failures.get((cik, label), (200, None))
        raw = json.dumps({**bodies[cik][label], "extra": SECRET}).encode()
        headers = Message()
        if delay is not None:
            headers["Retry-After"] = delay
        response = addinfourl(BytesIO(raw), headers, request.full_url, status)
        response.msg = "fixture"
        return response

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", _URLOPEN)
    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", exchange)
    return SimpleNamespace(
        bodies=bodies,
        events=events,
        failures=failures,
        clock=clock,
        add=lambda n: universe.main(["add", str(n)]),
        run=lambda *args: refresh.main(list(args), clock=lambda: clock.read() / 1e9),
    )


def audit(engine):
    runs = all_rows(engine, RefreshRunRecord)
    run = runs[-1]
    items = [row for row in all_rows(engine, RefreshItemRecord) if row.run_id == run.id]
    assert run.companies_total == len(items)
    for status in ("changed", "unchanged", "failed", "interrupted"):
        assert getattr(run, f"companies_{status}") == sum(row.status == status for row in items)
    return run, items


def test_lock_before_database_or_client(engine, harness, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("busy refresh touched database or client")

    monkeypatch.setattr(refresh, "SecHttpClient", forbidden)
    monkeypatch.setattr(refresh, "get_session_factory", forbidden)
    monkeypatch.setattr(refresh, "session_scope", forbidden)
    with refresh.maintenance():
        assert harness.run("--lock-timeout", "0") == 75
    assert all_rows(engine, RefreshRunRecord) == []


def test_partial_recovery_counters_and_pacing(engine, harness, caplog):
    for n in (3, 1, 2):
        assert harness.add(n) == 0
    with Session(engine) as session, session.begin():
        session.add(
            RefreshRunRecord(
                started_at=datetime.now(UTC),
                status="running",
                trigger="manual",
                companies_planned=0,
            )
        )
    harness.failures[2, "submissions"] = (500, None)
    assert harness.run("--trigger", "scheduled") == 1
    run, items = audit(engine)
    assert run.status == "partial" and run.trigger == "scheduled"
    stale = all_rows(engine, RefreshRunRecord)[0]
    assert stale.status == "abandoned" and stale.finished_at
    assert stale.abort_reason == "interrupted"
    assert complete(engine, run.id)
    assert [(r.cik, r.status) for r in items] == [(1, "changed"), (2, "failed"), (3, "changed")]
    failed = items[1]
    assert failed.failure_stage == "fetch" and failed.error_category == "upstream_unavailable"
    assert failed.error_type == "SecRetryExhaustedError"
    assert failed.submissions_disposition == "fetch_failed"
    assert failed.companyfacts_disposition == "not_fetched"
    assert failed.metrics_status == "not_requested"
    assert run.http_attempts == len(harness.events) == 7
    within_limit(harness.events)
    assert SECRET not in caplog.text
    assert SECRET not in str(
        all_rows(engine, RefreshRunRecord) + all_rows(engine, RefreshItemRecord)
    )


def test_unchanged_refresh_retains_provenance(database, engine, harness):
    assert harness.add(1) == 0
    assert harness.run() == 0
    _, (previous,) = audit(engine)
    files = set(database[2].rglob("*.json"))
    models = (SourceDocumentRecord, FilingRecord, FinancialDataPointRecord)
    before = [all_rows(engine, model) for model in models]
    assert harness.run() == 0
    run, (item,) = audit(engine)
    assert run.status == "succeeded" and item.status == "unchanged"
    assert run.companies_planned == 1 and complete(engine, run.id)
    assert item.submissions_disposition == item.companyfacts_disposition == "unchanged"
    assert item.submissions_source_document_id == previous.submissions_source_document_id
    assert item.companyfacts_source_document_id == previous.companyfacts_source_document_id
    assert (item.facts_written, item.filings_written) == (0, 0)
    assert item.metrics_status == "skipped_unchanged"
    assert set(database[2].rglob("*.json")) == files
    assert [all_rows(engine, model) for model in models] == before


def test_failure_after_archive_does_not_persist_staged_ids(engine, harness, caplog):
    assert harness.add(1) == 0
    assert harness.run() == 0
    _, (previous,) = audit(engine)
    harness.bodies[1]["companyfacts"]["facts"]["us-gaap"]["Assets"]["units"]["USD"][0]["val"] = 11
    assert harness.run() == 1
    run, (item,) = audit(engine)
    assert run.status == "failed" and item.error_category == "fact_conflict"
    assert item.submissions_source_document_id == previous.submissions_source_document_id
    assert item.submissions_disposition == "unchanged"
    assert item.companyfacts_disposition == "archived" and item.companyfacts_sha256
    assert item.companyfacts_source_document_id is None
    assert item.facts_written == item.filings_written == 0
    assert SECRET not in caplog.text and SECRET not in str(item)


@pytest.mark.parametrize("mode, attempts", [("429", 9), ("retry-after", 3), ("runtime", 2)])
def test_abort_records_remaining_companies(engine, harness, mode, attempts):
    for n in range(1, 6):
        assert harness.add(n) == 0
        if mode != "runtime":
            harness.failures[n, "submissions"] = (429, "60" if mode == "retry-after" else "0")
    assert harness.run("--max-runtime", "0.4" if mode == "runtime" else "1800") == 1
    run, items = audit(engine)
    assert run.status == ("partial" if mode == "runtime" else "failed")
    assert run.abort_reason == ("runtime_exceeded" if mode == "runtime" else "rate_limited_aborted")
    assert run.http_attempts == len(harness.events) == attempts
    assert not complete(engine, run.id)
    for item in items[3 if mode == "429" else 1 :]:
        assert item.status == "failed" and item.error_category == run.abort_reason
        assert item.submissions_disposition == item.companyfacts_disposition == "not_fetched"


def test_only_and_dry_run(database, engine, harness, monkeypatch, capsys):
    for n in (1, 2, 3):
        assert harness.add(n) == 0
    listings_refresh(database, payload([[1, "No match", "RENAMED", "NYSE"]]), step=1)
    with Session(engine) as session, session.begin():
        from ibi.db.models import TrackedCompanyRecord

        session.get(TrackedCompanyRecord, 2).ticker = "AMB"
        session.get(TrackedCompanyRecord, 3).ticker = "AMB"
    with monkeypatch.context() as mp:

        def forbidden(*args, **kwargs):
            pytest.fail("dry run acquired lock or constructed client")

        mp.setattr(refresh, "maintenance", forbidden)
        mp.setattr(refresh, "SecHttpClient", forbidden)
        assert harness.run("--only", "C1", "--dry-run") == 0
        assert "CIK0000000001" in capsys.readouterr().out
    assert all_rows(engine, RefreshRunRecord) == []
    assert harness.run("--only", "AMB") == harness.run("--only", "999") == 2
    assert all_rows(engine, RefreshRunRecord) == []
    assert harness.run("--only", "CIK1") == 0
    assert harness.run("--only", "C1") == 0
    assert len(harness.events) == 4


def test_fetched_hash_survives_failure_of_second_endpoint(engine, harness):
    assert harness.add(1) == 0
    harness.failures[1, "companyfacts"] = (500, None)
    assert harness.run() == 1
    run, (item,) = audit(engine)
    assert run.http_attempts == 4
    assert item.submissions_disposition == "fetched"
    assert item.companyfacts_disposition == "fetch_failed"
    assert item.submissions_sha256 and item.submissions_source_document_id is None


def test_malformed_response_text_is_excluded_from_audit(engine, harness, caplog):
    assert harness.add(1) == 0
    harness.bodies[1]["submissions"]["filings"]["recent"]["filingDate"] = [SECRET]
    assert harness.run() == 1
    _, (item,) = audit(engine)
    assert item.error_category == "malformed_payload"
    assert SECRET not in str(item) and SECRET not in caplog.text


def complete(engine, run_id):
    with Session(engine) as session:
        return refresh.refresh_run_complete(session, run_id)


def reconstruct(engine, item):
    with Session(engine) as session:
        facts = session.scalars(
            select(FinancialDataPointRecord).where(
                FinancialDataPointRecord.source_document_id == item.companyfacts_source_document_id
            )
        ).all()
        filings = session.scalars(
            select(FilingRecord).where(
                FilingRecord.source_document_id == item.submissions_source_document_id
            )
        ).all()
        return len(facts), len(filings)


def test_metrics_interruption_keeps_committed_financial_audit(engine, harness, monkeypatch):
    assert harness.add(1) == 0

    def interrupt(*args, **kwargs):
        (item,) = all_rows(engine, RefreshItemRecord)
        assert item.status == "changed" and item.metrics_status == "pending"
        assert item.companyfacts_source_document_id and item.submissions_source_document_id
        assert reconstruct(engine, item) == (item.facts_written, item.filings_written) == (2, 1)
        raise KeyboardInterrupt

    with monkeypatch.context() as mp:
        mp.setattr(ingest, "_build_metrics", interrupt)
        with pytest.raises(KeyboardInterrupt):
            harness.run()
    run, (item,) = audit(engine)
    assert (run.status, run.abort_reason, item.metrics_status) == (
        "failed",
        "interrupted",
        "interrupted",
    )
    assert item.status == "changed" and not complete(engine, run.id)
    assert harness.run() == 0
    assert reconstruct(engine, item) == (2, 1)


def test_hard_kill_reconciles_both_item_phases(engine, harness, monkeypatch):
    assert harness.add(1) == 0

    # Bypass the failure recorder to leave exactly the committed database
    # state a hard stop during metric processing would leave.
    def halt(*args, **kwargs):
        raise SystemExit(99)

    with monkeypatch.context() as mp:
        mp.setattr(ingest, "_build_metrics", halt)
        mp.setattr(refresh, "_interrupt_item", halt)
        with pytest.raises(SystemExit):
            harness.run()
    (run,) = all_rows(engine, RefreshRunRecord)
    (pending,) = all_rows(engine, RefreshItemRecord)
    assert run.status == "running" and pending.metrics_status == "pending"
    with Session(engine) as session, session.begin():
        session.get(RefreshRunRecord, run.id).companies_planned = 2
        refresh._start_item(session, run.id, COMPANIES[1])
    assert not complete(engine, run.id)
    assert harness.run() == 0
    stale = all_rows(engine, RefreshRunRecord)[0]
    first, second, _ = all_rows(engine, RefreshItemRecord)
    assert (stale.status, stale.abort_reason) == ("abandoned", "interrupted")
    assert (stale.companies_planned, stale.companies_total) == (2, 2)
    assert (stale.companies_changed, stale.companies_interrupted, stale.companies_failed) == (
        1,
        1,
        0,
    )
    assert first.status == "changed" and first.metrics_status == "interrupted"
    assert reconstruct(engine, first) == (first.facts_written, first.filings_written) == (2, 1)
    assert (second.status, second.metrics_status, second.error_category) == (
        "interrupted",
        "interrupted",
        "interrupted",
    )
    assert first.finished_at and second.finished_at
    assert not complete(engine, stale.id)


@pytest.mark.parametrize("crash", [True, False], ids=["inside-staging", "check-violation"])
def test_audit_staging_failure_rolls_financial_writes_back(engine, harness, monkeypatch, crash):
    assert harness.add(1) == 0
    before_sources = all_rows(engine, SourceDocumentRecord)
    stage = refresh._stage_item

    def fail_staging(session, run_id, cik, result):
        stage(session, run_id, cik, result)
        item = refresh._find_item(session, run_id, cik)
        if crash:
            session.flush()
            raise SystemExit(99)
        item.finished_at = None  # violates ck_refresh_item_completion
        session.flush()

    monkeypatch.setattr(refresh, "_stage_item", fail_staging)
    if crash:
        with pytest.raises(SystemExit, match="99"):
            harness.run()
    else:
        assert harness.run() == 1
    run, (item,) = audit(engine)
    assert run.status == "failed" and not complete(engine, run.id)
    assert item.status == ("interrupted" if crash else "failed")
    assert item.submissions_source_document_id is item.companyfacts_source_document_id is None
    assert item.facts_written == item.filings_written == 0
    assert item.companyfacts_disposition == "archived" and item.companyfacts_sha256
    assert all_rows(engine, SourceDocumentRecord) == before_sources
    assert all_rows(engine, FinancialDataPointRecord) == all_rows(engine, FilingRecord) == []
    if not crash:
        assert item.error_type == "IntegrityError"


@pytest.mark.parametrize("sigterm", [False, True], ids=["keyboard", "sigterm"])
def test_interruption_of_second_company_marks_incomplete(engine, harness, monkeypatch, sigterm):
    for n in range(1, 4):
        assert harness.add(n) == 0
    previous_handler = signal.getsignal(signal.SIGTERM)
    original = client.SecHttpClient.get_bytes

    def interrupt(self, url):
        if "CIK0000000002" in url:
            if sigterm:
                handler = signal.getsignal(signal.SIGTERM)
                assert callable(handler) and handler is not previous_handler
                signal.raise_signal(signal.SIGTERM)
            raise KeyboardInterrupt
        return original(self, url)

    monkeypatch.setattr(client.SecHttpClient, "get_bytes", interrupt)
    with pytest.raises(refresh.RefreshInterrupted if sigterm else KeyboardInterrupt):
        harness.run()
    assert signal.getsignal(signal.SIGTERM) is previous_handler
    run, items = audit(engine)
    assert run.status == "failed" and run.abort_reason == "interrupted"
    assert (run.companies_planned, run.companies_total, run.companies_interrupted) == (3, 2, 1)
    assert [item.status for item in items] == ["changed", "interrupted"]
    assert not complete(engine, run.id)


def test_sec_404_is_unavailable(engine, harness):
    assert harness.add(1) == 0
    harness.failures[1, "companyfacts"] = (404, None)
    assert harness.run() == 0
    run, (item,) = audit(engine)
    assert item.companyfacts_disposition == "unavailable"
    assert item.companyfacts_sha256 is item.companyfacts_source_document_id is None
    assert item.submissions_disposition == "archived" and complete(engine, run.id)


def test_completeness_fails_closed_for_unfinished_metrics(engine, harness):
    assert harness.add(1) == 0
    assert harness.run() == 0
    run, (item,) = audit(engine)
    assert complete(engine, run.id)
    for metrics_status in ("pending", "interrupted"):
        with Session(engine) as session, session.begin():
            session.get(RefreshItemRecord, item.id).metrics_status = metrics_status
        assert not complete(engine, run.id)
    with Session(engine) as session, session.begin():
        session.get(RefreshItemRecord, item.id).metrics_status = "built"
        session.get(RefreshRunRecord, run.id).companies_planned += 1
    assert not complete(engine, run.id)


def metric_checks(engine, item):
    return [r for r in all_rows(engine, RefreshMetricCheckRecord) if r.item_id == item.id]


def add_unrelated_fact(engine):
    with Session(engine) as session, session.begin():
        fact = session.query(FinancialDataPointRecord).first()
        fields = {
            c.name: getattr(fact, c.name)
            for c in FinancialDataPointRecord.__table__.columns
            if c.name not in {"id", "metric_id"}
        }
        session.add(FinancialDataPointRecord(metric_id="us-gaap:UnrelatedFixture", **fields))


def test_metric_watermarks_verify_new_irrelevant_input(engine, harness, monkeypatch):
    from ibi.financial_engine import results_store

    assert harness.add(1) == 0
    assert harness.run() == 0
    _, (first,) = audit(engine)
    assert {check.outcome for check in metric_checks(engine, first)} == {"created"}
    assert SECRET not in str(all_rows(engine, RefreshMetricCheckRecord))
    add_unrelated_fact(engine)

    assert harness.run() == 0
    _, (second,) = audit(engine)
    checks = metric_checks(engine, second)
    assert len(checks) == 2
    assert {c.outcome for c in checks} == {"unchanged"}
    assert min(c.fact_watermark for c in checks) > max(
        c.fact_watermark for c in metric_checks(engine, first)
    )

    def forbidden(*args):
        pytest.fail("already verified inputs triggered a generation build")

    monkeypatch.setattr(results_store, "build_generation", forbidden)
    assert harness.run() == 0
    _, (third,) = audit(engine)
    checks = metric_checks(engine, third)
    assert len(checks) == 2
    assert {c.outcome for c in checks} == {"skipped_verified"}
    assert third.metrics_status == "skipped_unchanged"


def test_manifest_change_prevents_both_skip_paths(engine, harness, monkeypatch):
    from ibi.financial_engine import results_store
    from ibi.financial_engine.policy import SelectionPolicy

    assert harness.add(1) == 0
    assert harness.run() == 0
    calls = []
    original = results_store.build_generation

    def observe(*args):
        calls.append(args[2])
        return original(*args)

    monkeypatch.setattr(results_store, "build_generation", observe)
    monkeypatch.setattr(SelectionPolicy, "manifest_hash", lambda self: "a" * 64)
    assert harness.run() == 1
    _, (item,) = audit(engine)
    assert calls
    assert item.metrics_status == "failed" and item.error_type == "PolicyManifestMismatchError"
    assert metric_checks(engine, item) == []


def test_failed_metric_transaction_retries_even_when_sec_is_unchanged(engine, harness, monkeypatch):
    from ibi.financial_engine import results_store

    assert harness.add(1) == 0
    original = results_store.build_generation

    def fail_second(*args):
        if args[2] == "ibi:free_cash_flow":
            raise RuntimeError(SECRET)
        return original(*args)

    with monkeypatch.context() as mp:
        mp.setattr(results_store, "build_generation", fail_second)
        assert harness.run() == 1
    _, (failed,) = audit(engine)
    assert failed.error_category == "metrics" and failed.facts_written > 0
    assert metric_checks(engine, failed) == [] and SECRET not in str(failed)

    assert harness.run() == 0
    _, (retried,) = audit(engine)
    assert retried.status == "unchanged" and retried.metrics_status == "built"
    assert {c.outcome for c in metric_checks(engine, retried)} == {"created"}


def test_interrupt_inside_metrics_callback_rolls_back_builds_and_checks(
    engine, harness, monkeypatch
):
    assert harness.add(1) == 0
    stage_metrics = refresh._stage_metrics

    def interrupt(session, run_id, cik, checks):
        stage_metrics(session, run_id, cik, checks)
        session.flush()
        assert len(session.scalars(select(MetricGenerationRecord)).all()) == 2
        assert len(session.scalars(select(RefreshMetricCheckRecord)).all()) == 2
        assert refresh._find_item(session, run_id, cik).metrics_status == "built"
        raise KeyboardInterrupt

    with monkeypatch.context() as mp:
        mp.setattr(refresh, "_stage_metrics", interrupt)
        with pytest.raises(KeyboardInterrupt):
            harness.run()
    run, (item,) = audit(engine)
    assert run.abort_reason == "interrupted" and item.metrics_status == "interrupted"
    assert item.status == "changed" and reconstruct(engine, item) == (2, 1)
    assert not complete(engine, run.id) and metric_checks(engine, item) == []
    assert all_rows(engine, MetricGenerationRecord) == []
    assert harness.run() == 0
    _, (recovered,) = audit(engine)
    assert recovered.status == "unchanged" and recovered.metrics_status == "built"
    assert {check.outcome for check in metric_checks(engine, recovered)} == {"created"}


def test_interrupt_after_metrics_commit_preserves_audit_but_excludes_unfinalized(
    engine,
    harness,
    monkeypatch,
):
    from ibi.financial_engine import results_store

    assert harness.add(1) == 0
    assert harness.run() == 0
    old_generations = all_rows(engine, MetricGenerationRecord)
    add_unrelated_fact(engine)

    def interrupt(*args, **kwargs):
        raise SystemExit(99)

    with monkeypatch.context() as mp:
        mp.setattr(refresh, "_finalize_item", interrupt)
        with pytest.raises(SystemExit, match="99"):
            harness.run()
    run, (item,) = audit(engine)
    assert run.status == "failed" and run.abort_reason == "interrupted"
    assert item.metrics_status == "built" and item.duration_ms is None
    checks = metric_checks(engine, item)
    assert len(checks) == 2 and {check.outcome for check in checks} == {"unchanged"}
    assert all_rows(engine, MetricGenerationRecord) == old_generations
    assert not complete(engine, run.id)

    calls = []
    build = results_store.build_generation

    def observe(*args):
        calls.append(args[2])
        return build(*args)

    monkeypatch.setattr(results_store, "build_generation", observe)
    assert harness.run() == 0
    run, (recovered,) = audit(engine)
    assert len(calls) == 2
    assert recovered.metrics_status == "built" and complete(engine, run.id)
    assert harness.run() == 0
    _, (verified,) = audit(engine)
    assert len(calls) == 2
    assert verified.metrics_status == "skipped_unchanged"
    assert {check.outcome for check in metric_checks(engine, verified)} == {"skipped_verified"}


@pytest.mark.parametrize(
    "status, metrics_status",
    [
        ("changed", "pending"),
        ("changed", "interrupted"),
        ("failed", "built"),
        ("interrupted", "built"),
    ],
)
def test_verifier_excludes_checks_from_ineligible_items(
    engine,
    harness,
    status,
    metrics_status,
):
    assert harness.add(1) == 0
    assert harness.run() == 0
    add_unrelated_fact(engine)
    assert harness.run() == 0
    _, (checked,) = audit(engine)
    with Session(engine) as session, session.begin():
        item = session.get(RefreshItemRecord, checked.id)
        item.status, item.metrics_status = status, metrics_status
    assert harness.run() == 0
    _, (current,) = audit(engine)
    assert {check.outcome for check in metric_checks(engine, current)} == {"unchanged"}


@pytest.mark.parametrize("commit", [True, False], ids=["commit", "rollback"])
def test_concurrent_quarantine_cannot_advance_verified_watermark(
    engine,
    harness,
    monkeypatch,
    commit,
):
    from ibi.financial_engine import results_store as store

    assert harness.add(1) == 0
    tags = harness.bodies[1]["companyfacts"]["facts"]["us-gaap"]
    tags["CostOfRevenue"] = deepcopy(tags["Revenues"])
    tags["CostOfRevenue"]["units"]["USD"][0]["val"] = 5
    assert harness.run() == 0
    add_unrelated_fact(engine)
    assert harness.run() == 0
    entity_id = COMPANIES[0].entity_id
    with Session(engine) as reader:
        revenue_id = reader.scalar(
            select(FinancialDataPointRecord.id).where(
                FinancialDataPointRecord.metric_id == "us-gaap:Revenues"
            )
        )
        before = store.entity_input_watermarks(reader, entity_id)
    old_generations = all_rows(engine, MetricGenerationRecord)

    postgres = engine.dialect.name == "postgresql"
    blocked = Event()
    verify = refresh._verified_metrics
    acquire = store.acquire_entity_write_lock

    def observe_writer_lock(session, locked_entity):
        if session.info.get("quarantine_writer"):
            assert locked_entity == entity_id
            if postgres:
                assert (
                    session.scalar(
                        text("SELECT pg_try_advisory_xact_lock(:key)"),
                        {"key": entity_lock_key(locked_entity)},
                    )
                    is False
                )
                blocked.set()
        acquire(session, locked_entity)

    def quarantine():
        with Session(engine, info={"quarantine_writer": True}) as writer:
            quarantine_id = store.quarantine_fact(writer, revenue_id, "fixture quarantine")
            if commit:
                writer.commit()
            else:
                writer.rollback()
            return quarantine_id

    with ThreadPoolExecutor(max_workers=1) as pool, monkeypatch.context() as patch:
        future = None

        def quarantine_after_verification(session, verified_entity):
            nonlocal future
            covered = verify(session, verified_entity)
            assert covered == {"ibi:gross_margin", "ibi:free_cash_flow"}
            future = pool.submit(quarantine)
            if postgres:
                # The writer must see the refresh's lock before it can insert.
                assert blocked.wait(timeout=10)
                assert not future.done()
            else:
                # SQLite can commit between eligibility and audit persistence.
                future.result(timeout=10)
            return covered

        patch.setattr(store, "acquire_entity_write_lock", observe_writer_lock)
        patch.setattr(refresh, "_verified_metrics", quarantine_after_verification)
        assert harness.run() == 0
        assert future is not None
        quarantine_id = future.result(timeout=10)

    _, (item,) = audit(engine)
    checks = metric_checks(engine, item)
    assert len(checks) == 2
    for check in checks:
        assert check.outcome == "skipped_verified"
        assert (check.fact_watermark, check.filing_watermark, check.quarantine_watermark) == before

    calls = []
    build = store.build_generation

    def observe_build(session, entity, metric, versions):
        calls.append(metric)
        return build(session, entity, metric, versions)

    monkeypatch.setattr(store, "build_generation", observe_build)
    with Session(engine) as reader:
        assert store.entity_input_watermarks(reader, entity_id)[2] == (
            quarantine_id if commit else before[2]
        )

    if commit:
        # Quarantining used revenue would rewrite history under the same
        # policy. The existing builder must detect and reject that change.
        assert harness.run() == 1
        _, (retry,) = audit(engine)
        assert calls == ["ibi:gross_margin"]
        assert retry.metrics_status == "failed" and retry.error_type == "RetroactiveDriftError"
        assert metric_checks(engine, retry) == []
    else:
        assert harness.run() == 0
        assert calls == []
    assert all_rows(engine, MetricGenerationRecord) == old_generations
