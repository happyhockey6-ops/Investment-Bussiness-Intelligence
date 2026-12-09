"""Exercise refresh through the real client against an offline HTTP transport."""

import json
import urllib.request
from datetime import UTC, datetime
from email.message import Message
from functools import partial
from io import BytesIO
from types import SimpleNamespace
from urllib.response import addinfourl

import pytest
from sqlalchemy.orm import Session

from ibi.config import get_settings
from ibi.data_engine.sec_edgar import client, pacing, refresh
from ibi.db.models import (
    FilingRecord,
    FinancialDataPointRecord,
    RefreshItemRecord,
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
    for status in ("changed", "unchanged", "failed"):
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
            RefreshRunRecord(started_at=datetime.now(UTC), status="running", trigger="manual")
        )
    harness.failures[2, "submissions"] = (500, None)
    assert harness.run("--trigger", "scheduled") == 1
    run, items = audit(engine)
    assert run.status == "partial" and run.trigger == "scheduled"
    stale = all_rows(engine, RefreshRunRecord)[0]
    assert stale.status == "abandoned" and stale.finished_at
    assert [(r.cik, r.status) for r in items] == [(1, "changed"), (2, "failed"), (3, "changed")]
    failed = items[1]
    assert failed.failure_stage == "fetch" and failed.error_category == "upstream_unavailable"
    assert failed.error_type == "SecRetryExhaustedError"
    assert failed.submissions_disposition == "unavailable"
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
    assert item.submissions_disposition == "unavailable"
    assert item.submissions_sha256 and item.submissions_source_document_id is None


def test_malformed_response_text_is_excluded_from_audit(engine, harness, caplog):
    assert harness.add(1) == 0
    harness.bodies[1]["submissions"]["filings"]["recent"]["filingDate"] = [SECRET]
    assert harness.run() == 1
    _, (item,) = audit(engine)
    assert item.error_category == "malformed_payload"
    assert SECRET not in str(item) and SECRET not in caplog.text
