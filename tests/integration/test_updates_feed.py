"""Refresh history is sourced from the real offline refresh orchestrator."""

from copy import deepcopy
from decimal import Decimal
from html.parser import HTMLParser
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.orm import Session, sessionmaker

from ibi.api.app import create_app
from ibi.core.formatting import _exact_value
from ibi.data_engine.sec_edgar import client, refresh
from ibi.db.models import (
    FinancialDataPointRecord,
    RefreshItemRecord,
    RefreshRunRecord,
    TrackedCompanyRecord,
)
from ibi.financial_engine import results_store
from ibi.updates import reads
from tests.integration.test_sec_refresh import add_unrelated_fact, audit
from tests.integration.test_sec_refresh import harness as harness
from tests.integration.test_security_listings import database as database
from tests.integration.test_tracked_universe import engine as engine


@pytest.fixture
def complete_run(engine, harness):
    assert harness.add(1) == 0
    tags = harness.bodies[1]["companyfacts"]["facts"]["us-gaap"]
    tags["CostOfRevenue"] = deepcopy(tags["Revenues"])
    tags["CostOfRevenue"]["units"]["USD"][0]["val"] = 5
    tags["Revenues"]["units"]["USD"][0]["val"] = 12345.125
    tags["Assets"]["units"]["USD"][0]["val"] = 0
    tags["FixtureOtherFact"] = deepcopy(tags["Assets"])
    assert harness.run() == 0
    return audit(engine)[0].id


def load(engine, run_id, **kwargs):
    with Session(engine) as session:
        return reads.load_run(session, run_id, **kwargs)


@pytest.mark.parametrize(
    "state, metrics, missing, expected, reasons",
    [
        ("abandoned", "interrupted", 0, "incomplete", ("Run status: abandoned.",)),
        ("failed", "built", 1, "incomplete", ("Planned companies without audit items: 1.",)),
        ("succeeded", "pending", 0, "incomplete", ("Metric processing pending.",)),
        ("succeeded", "interrupted", 0, "incomplete", ("Metric processing interrupted.",)),
        ("running", "pending", 0, "in_progress", ("Metric processing pending.",)),
    ],
)
def test_completeness_states(engine, complete_run, state, metrics, missing, expected, reasons):
    with Session(engine) as session, session.begin():
        run = session.get(RefreshRunRecord, complete_run)
        run.status = state
        run.companies_planned += missing
        if state == "abandoned":
            run.abort_reason = "interrupted"
        item = session.scalar(select(RefreshItemRecord).where(RefreshItemRecord.run_id == run.id))
        item.metrics_status = metrics
    result = load(engine, complete_run)
    assert result.completeness == expected
    assert set(reasons).issubset(result.incomplete_reasons)
    if metrics in {"pending", "interrupted"}:
        assert [ref.cik for ref in result.affected] == [1]


def test_real_abort_and_fetch_failure(engine, harness):
    for n in (1, 2):
        assert harness.add(n) == 0
    harness.failures[1, "submissions"] = (429, "60")
    assert harness.run() == 1
    view = load(engine, audit(engine)[0].id)
    assert view.completeness == "incomplete"
    assert view.incomplete_reasons == (
        "Run status: failed.",
        "Abort reason: rate_limited_aborted.",
    )
    assert [c.kind for c in view.companies] == ["failed", "failed"]
    assert [c.cik for c in view.affected] == [1, 2]
    assert all(not c.key_facts and not c.filings for c in view.companies)


def test_real_keyboard_interrupt(engine, harness, monkeypatch):
    for n in (1, 2, 3):
        assert harness.add(n) == 0
    original = client.SecHttpClient.get_bytes

    def interrupt(self, url):
        if "CIK0000000002" in url:
            raise KeyboardInterrupt
        return original(self, url)

    monkeypatch.setattr(client.SecHttpClient, "get_bytes", interrupt)
    with pytest.raises(KeyboardInterrupt):
        harness.run()
    view = load(engine, audit(engine)[0].id)
    assert view.completeness == "incomplete"
    assert "Planned companies without audit items: 1." in view.incomplete_reasons
    assert "Interrupted audit items." in view.incomplete_reasons
    assert view.companies[1].kind == "interrupted"


def test_read_model_order_formats_and_metric_checks(engine, harness, complete_run):
    with patch.object(results_store, "build_generation", side_effect=AssertionError("write")):
        run = load(engine, complete_run)
    assert (run.completeness, run.incomplete_reasons) == ("complete", ())
    (company,) = run.companies
    assert company.kind == "changed"
    assert [fact.line_label for fact in company.key_facts] == [
        "Revenue",
        "Cost of revenue",
        "Total assets",
    ]
    assert company.key_facts[0].value == Decimal("12345.125")
    assert company.key_facts[-1].value == Decimal(0)
    assert company.other_fact_count == 1
    assert {m.label for m in company.metrics} == {"Gross margin"}
    assert company.filings[0].sec_url.startswith("https://www.sec.gov/Archives/")
    assert company.companyfacts_source.content_length > 0
    assert harness.run() == 0
    unchanged_id = audit(engine)[0].id
    (unchanged,) = load(engine, unchanged_id).companies
    assert unchanged.kind == "unchanged" and not unchanged.metrics
    add_unrelated_fact(engine)
    assert harness.run() == 0
    verified_id = audit(engine)[0].id
    (verified,) = load(engine, verified_id).companies
    assert verified.metrics_status == "built" and not verified.metrics
    # Changed bytes with identical financial content create an archive only.
    harness.bodies[1]["submissions"]["extra_metadata"] = "new"
    assert harness.run() == 0
    newest_id = audit(engine)[0].id
    (newest,) = load(engine, newest_id).companies
    assert newest.kind == "no_new_data" and not newest.filings
    with Session(engine) as session:
        assert [r.run_id for r in reads.load_runs(session)] == [
            newest_id,
            verified_id,
            unchanged_id,
            complete_run,
        ]
        assert [r.run_id for r in reads.load_runs(session, after_run_id=complete_run)] == [
            unchanged_id,
            verified_id,
            newest_id,
        ]


@pytest.mark.parametrize(
    "number, expected", [("-1234.25000", "-1,234.25"), ("-0.000", "0"), ("1E-12", "0.000000000001")]
)
def test_exact_format(number, expected):
    assert _exact_value(Decimal(number)) == expected


def test_metric_failure_preserves_committed_writes(engine, harness, monkeypatch):
    assert harness.add(1) == 0

    def fail(*args):
        raise RuntimeError("fixture")

    monkeypatch.setattr(results_store, "build_generation", fail)
    assert harness.run() == 1
    view = load(engine, audit(engine)[0].id)
    (company,) = view.companies
    assert company.kind == "changed"
    assert company.metrics_status == "failed" and company.error_category == "metrics"
    assert company.filings and company.key_facts and not company.metrics
    assert view.affected == (company.ref,)


@pytest.mark.parametrize(
    "field, value", [("facts_written", 99), ("companyfacts_source_document_id", None)]
)
def test_inconsistent_evidence_fails_closed(engine, complete_run, field, value):
    with Session(engine) as session, session.begin():
        item = session.scalar(
            select(RefreshItemRecord).where(RefreshItemRecord.run_id == complete_run)
        )
        setattr(item, field, value)
        assert refresh.refresh_run_complete(session, complete_run)
    view = load(engine, complete_run)
    assert view.completeness == "incomplete"
    (company,) = view.companies
    assert company.kind == "inconsistent"
    assert not (company.filings or company.key_facts or company.metrics)
    filtered = load(engine, complete_run, company_ciks={9})
    assert filtered.companies == () and filtered.completeness == "incomplete"
    assert filtered.affected == (company.ref,)
    assert filtered.incomplete_reasons == (
        "Evidence does not match the audit record.",
        "Company filter applies to display only. Completeness covers the entire run.",
    )


def test_bounded_queries_and_cap(engine, harness, monkeypatch):
    for n in (1, 2, 3):
        assert harness.add(n) == 0
        tags = harness.bodies[n]["companyfacts"]["facts"]["us-gaap"]
        for i in range(60):
            tags[f"FixtureCustom{i}"] = deepcopy(tags["Assets"])
    assert harness.run() == 0
    statements = []

    def count(conn, cursor, statement, *args):
        statements.append(statement)

    monkeypatch.setattr(reads, "FACT_LIMIT", 5)
    event.listen(engine, "before_cursor_execute", count)
    try:
        run = load(engine, audit_id := audit(engine)[0].id)
        # audit() itself uses two SELECTs.
        assert len(statements) <= 2 + 6 + len(run.companies)
        assert len([s for s in statements if "count(*) OVER" in s]) == 3
        assert run.run_id == audit_id and run.completeness == "complete"
        assert all(c.large_update and c.other_fact_count == 60 for c in run.companies)
    finally:
        event.remove(engine, "before_cursor_execute", count)


class Links(HTMLParser):
    def handle_starttag(self, tag, attrs):
        assert tag != "script"
        attrs = dict(attrs)
        for field in ("href", "src"):
            if field in attrs:
                value = attrs[field]
                if not value.startswith("/"):
                    assert urlsplit(value).scheme == "https"
                    assert urlsplit(value).netloc == "www.sec.gov"


def test_html_security_escaping_and_read_only(engine, complete_run, monkeypatch):
    hostile = '<img src="https://outside.invalid">'
    with Session(engine) as session, session.begin():
        session.get(TrackedCompanyRecord, 1).name = hostile
        fact = session.scalar(
            select(FinancialDataPointRecord).where(
                FinancialDataPointRecord.metric_id == "us-gaap:Revenues"
            )
        )
        fact.metric_id = hostile
        fact.unit = "<unexpected>"
    # Include the hostile tag in the display lookup to exercise its renderer.
    monkeypatch.setitem(reads._TAGS, hostile, (0, "Revenue"))
    statements = []

    def count(conn, cursor, statement, *args):
        statements.append(statement.lstrip().split()[0].upper())

    event.listen(engine, "before_cursor_execute", count)
    try:
        app = TestClient(create_app(sessionmaker(bind=engine)))
        with patch.object(results_store, "build_generation", side_effect=AssertionError("write")):
            pages = [app.get("/whats-new"), app.get(f"/whats-new/runs/{complete_run}")]
            missing = app.get("/whats-new/runs/99999")
        assert missing.status_code == 404 and "text/html" in missing.headers["content-type"]
        for page in [*pages, missing]:
            assert "default-src 'none'" in page.headers["content-security-policy"]
            assert page.headers["Referrer-Policy"] == "no-referrer"
            assert page.headers["X-Content-Type-Options"] == "nosniff"
        for page in pages:
            assert page.status_code == 200 and "12,345.125 &lt;unexpected&gt;" in page.text
            assert hostile not in page.text and "&lt;img" in page.text
            Links().feed(page.text)
        assert set(statements) <= {"SELECT", "BEGIN", "SET"}
    finally:
        event.remove(engine, "before_cursor_execute", count)
