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

from ibi.api import updates_page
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
from tests.integration.test_sec_edgar_ingestion import _load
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

    for n in (1, 2, 3):
        for document in harness.bodies[n].values():
            document["fixture_revision"] = 2
    assert harness.run() == 0
    run_id = audit(engine)[0].id
    statements.clear()
    event.listen(engine, "before_cursor_execute", count)
    try:
        run = load(engine, run_id)
        assert run.completeness == "complete"
        assert [c.kind for c in run.companies] == ["no_new_data"] * 3
        assert len(statements) <= 8
        assert len([s for s in statements if "GROUP BY" in s and ".source_document_id" in s]) == 2
        assert not any("count(*) OVER" in s for s in statements)
    finally:
        event.remove(engine, "before_cursor_execute", count)


class Links(HTMLParser):
    def handle_starttag(self, tag, attrs):
        assert tag != "script"
        attrs = dict(attrs)
        for field in ("href", "src"):
            if field in attrs:
                value = attrs[field]
                if not value.startswith(("/", "?")):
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


def test_large_refresh_html_has_bounded_evidence_panels(engine, harness):
    assert harness.add(1) == 0
    body = harness.bodies[1]
    recent = body["submissions"]["filings"]["recent"]
    for values in recent.values():
        values.clear()
    tags = body["companyfacts"]["facts"]["us-gaap"]
    for tag in tags.values():
        tag["units"]["USD"].clear()
    tags["CostOfRevenue"] = {"units": {"USD": []}}
    for number, year in enumerate(range(1913, 2024), start=1):
        accession = f"0000000001-{(year + 1) % 100:02d}-{number:06d}"
        end, filed = f"{year}-12-31", f"{year + 1}-02-01"
        entry = {"accn": accession, "end": end, "filed": filed, "form": "10-K"}
        fields = {
            "accessionNumber": accession,
            "filingDate": filed,
            "form": "10-K",
            "reportDate": end,
            "primaryDocument": "test.htm",
            "items": "",
            "acceptanceDateTime": f"{filed}T15:00:00Z",
        }
        for key, value in fields.items():
            recent[key].append(value)
        tags["Assets"]["units"]["USD"].append(dict(entry, val=10))
        if year != 2023:
            for tag, value in (("Revenues", 100), ("CostOfRevenue", 50)):
                tags[tag]["units"]["USD"].append(dict(entry, val=value, start=f"{year}-01-01"))
    assert harness.run() == 0
    run_id = audit(engine)[0].id
    (company,) = load(engine, run_id).companies
    facts, filings, metrics = len(company.key_facts), len(company.filings), len(company.metrics)
    assert facts >= 300 and metrics >= 100
    assert company.key_facts[0].line_label == "Revenue"  # R5 remains statement-first.
    app = TestClient(create_app(sessionmaker(bind=engine)))
    for url, fact_cap, filing_cap, metric_cap, link in (
        ("/whats-new", 6, 3, 6, f"href='/whats-new/runs/{run_id}'>View run details"),
        (f"/whats-new/runs/{run_id}", 60, 25, 60, "href='/companies/1'>Full history"),
    ):
        response = app.get(url)
        assert response.status_code == 200 and len(response.content) < 200_000
        html = response.text
        assert html.count("Reported financial fact") == fact_cap
        assert html.count("New SEC filing") == filing_cap
        assert html.count("Stored metric result") == metric_cap
        assert f"+{filings - filing_cap} more filings, {facts - fact_cap} more key facts" in html
        assert f"{metrics - metric_cap} more calculations" in html
        assert link in html
        first = html.split("<h5>Key financial facts</h5>")[1].split("</summary>", 1)[0]
        assert "Total assets" in first and "As of 2023-12-31" in first


@pytest.mark.parametrize("archived_endpoint", ["both", "submissions", "companyfacts"])
def test_zero_write_mismatch_fails_closed(engine, complete_run, archived_endpoint):
    with Session(engine) as session, session.begin():
        item = session.scalar(
            select(RefreshItemRecord).where(RefreshItemRecord.run_id == complete_run)
        )
        item.facts_written = item.filings_written = 0
        for endpoint in ("submissions", "companyfacts"):
            if archived_endpoint not in {"both", endpoint}:
                setattr(item, f"{endpoint}_disposition", "unchanged")
        assert refresh.refresh_run_complete(session, complete_run)

    statements = []

    def count(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", count)
    try:
        run = load(engine, complete_run)
        grouped = [
            query for query in statements if "GROUP BY" in query and ".source_document_id" in query
        ]
        assert len(grouped) == (2 if archived_endpoint == "both" else 1)
        assert not any("count(*) OVER" in query for query in statements)
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert run.completeness == "incomplete"
    (company,) = run.companies
    assert company.kind == "inconsistent"
    assert not (company.filings or company.key_facts or company.metrics)
    app = TestClient(create_app(sessionmaker(bind=engine)))
    html = app.get("/whats-new").text
    assert "Evidence does not match the audit record." in html
    assert "Reported financial fact" not in html and "New SEC filing" not in html


def test_partial_run_shows_actual_outcome_and_failed_ticker(engine, harness):
    for cik in (1, 2):
        assert harness.add(cik) == 0
    harness.failures[2, "companyfacts"] = (500, None)
    assert harness.run() == 1
    run_id = audit(engine)[0].id
    run = load(engine, run_id)
    assert (run.completeness, run.status) == ("complete", "partial")
    assert [c.ticker for c in run.affected] == ["C2"]
    app = TestClient(create_app(sessionmaker(bind=engine)))
    for url in ("/whats-new", f"/whats-new/runs/{run_id}"):
        html = app.get(url).text
        assert "Complete</span> · partial" in html
        assert "Audit history complete — 1 company did not refresh successfully: C2" in html
        assert " · succeeded" not in html


@pytest.fixture
def aapl_universe(harness):
    """Use the AAPL snapshots for six synthetic CIKs with distinct accessions."""
    for cik in range(1, 7):
        assert harness.add(cik) == 0
        submissions = _load("aapl_submissions.json")
        companyfacts = _load("aapl_companyfacts.json")
        recent = submissions["filings"]["recent"]
        entries = [
            row
            for tags in companyfacts["facts"].values()
            for tag in tags.values()
            for unit in tag["units"].values()
            for row in unit
        ]
        accessions = sorted(set(recent["accessionNumber"]) | {row["accn"] for row in entries})
        remapped = {
            accession: f"{cik:010d}-{accession.split('-')[1]}-{number:06d}"
            for number, accession in enumerate(accessions, start=1)
        }
        recent["accessionNumber"] = [remapped[a] for a in recent["accessionNumber"]]
        for row in entries:
            row["accn"] = remapped[row["accn"]]
        harness.bodies[cik] = {"submissions": submissions, "companyfacts": companyfacts}
    return harness


def _counts(company):
    return (
        f"{len(company.filings)} filings · {len(company.key_facts)} key facts · "
        f"{len(company.metrics)} calculations"
    )


def test_company_card_budget_and_pagination(engine, aapl_universe, monkeypatch):
    monkeypatch.setattr(updates_page, "LIST_CARD_BUDGET", 2)
    monkeypatch.setattr(updates_page, "DETAIL_PAGE_SIZE", 2)
    assert aapl_universe.run() == 0
    run_id = audit(engine)[0].id
    actual = load(engine, run_id)
    assert [c.kind for c in actual.companies] == ["changed"] * 6
    hostile = "Company <img src='https://bad.invalid'>"
    with Session(engine) as session, session.begin():
        session.get(TrackedCompanyRecord, 6).name = hostile
    app = TestClient(create_app(sessionmaker(bind=engine)))
    listing = app.get("/whats-new").text
    assert listing.count("<article class=item") == 2
    assert listing.count("View run details</a>") == 1
    for company in actual.companies[2:]:
        assert f"C{company.ref.cik} · Changed · {_counts(company)}" in listing
    assert hostile not in listing and "Company &lt;img" in listing
    Links().feed(listing)

    found = []
    for number in range(1, 4):
        response = app.get(f"/whats-new/runs/{run_id}?page={number}&ignore=yes")
        assert response.status_code == 200
        html = response.text
        assert f"Page {number} of 3" in html
        assert html.count("<article class=item") == 2
        assert ("Previous page" in html) == (number > 1)
        assert ("Next page" in html) == (number < 3)
        index = html.split("<ul class=company-index>")[1].split("</ul>")[0]
        assert index.count("<li>") == 6
        assert hostile not in index and "Company &lt;img" in index
        for company in actual.companies:
            cik = company.ref.cik
            assert f"?page={(cik - 1) // 2 + 1}#c-{cik}" in index
            assert _counts(company) in index
            if f"<article class=item id='c-{cik}'>" in html:
                found.append(cik)
        Links().feed(html)
    assert found == list(range(1, 7))
    for invalid in ("4", "0", "x", "-1", "1.5"):
        response = app.get(f"/whats-new/runs/{run_id}?page={invalid}")
        assert response.status_code == 404 and "Refresh run not found" in response.text


def test_page_limits_keep_incomplete_warnings(engine, aapl_universe, monkeypatch):
    monkeypatch.setattr(updates_page, "LIST_CARD_BUDGET", 2)
    monkeypatch.setattr(updates_page, "DETAIL_PAGE_SIZE", 2)
    aapl_universe.failures[6, "submissions"] = (429, "60")
    assert aapl_universe.run() == 1
    run_id = audit(engine)[0].id
    app = TestClient(create_app(sessionmaker(bind=engine)))
    urls = ["/whats-new"] + [f"/whats-new/runs/{run_id}?page={n}" for n in range(1, 4)]
    for url in urls:
        response = app.get(url)
        assert response.status_code == 200
        assert "Incomplete refresh history" in response.text
        assert "Affected companies · C6" in response.text
        assert "C6 · Failed · rate_limited" in response.text
        assert "C6 · Failed · 0 filings" not in response.text


def test_page_budget_bounds_multiple_real_runs(engine, aapl_universe):
    runs = []
    for refresh_number in range(3):
        if refresh_number:
            for cik in range(1, 7):
                assets = aapl_universe.bodies[cik]["companyfacts"]["facts"]["us-gaap"]["Assets"]
                facts = assets["units"]["USD"]
                facts.extend(
                    dict(row, accn=f"{cik:010d}-27-{refresh_number * 100 + n:06d}")
                    for n, row in enumerate(facts[:12])
                )
        assert aapl_universe.run() == 0
        run_id = audit(engine)[0].id
        assert [company.kind for company in load(engine, run_id).companies] == ["changed"] * 6
        runs.append(run_id)
    app = TestClient(create_app(sessionmaker(bind=engine)))
    listing = app.get("/whats-new").text
    assert listing.count("<article class=item") == updates_page.LIST_CARD_BUDGET
    assert listing.count("class='hero feed-run'") == 3
    assert listing.count("<details>") <= updates_page.LIST_CARD_BUDGET * 15
    for run_id in runs:
        for number in (1, 2):
            response = app.get(f"/whats-new/runs/{run_id}?page={number}")
            assert response.status_code == 200 and len(response.content) < 1_000_000
            assert response.text.count("<details>") <= updates_page.DETAIL_PAGE_SIZE * 145


def test_empty_run_has_exactly_one_page(engine, harness):
    assert harness.run() == 0
    run_id = audit(engine)[0].id
    app = TestClient(create_app(sessionmaker(bind=engine)))
    assert "Page 1 of 1" in app.get(f"/whats-new/runs/{run_id}").text
    assert app.get(f"/whats-new/runs/{run_id}?page=2").status_code == 404
