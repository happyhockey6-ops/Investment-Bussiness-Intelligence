"""Presentation contracts for every evidence role, disclosure and theme."""

import re
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from html import escape
from html.parser import HTMLParser
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from ibi.api import render
from ibi.api.app import create_app
from ibi.core.types import EvidenceRef
from ibi.data_engine.sec_edgar.fixed_universe import FixedUniverseEntity
from ibi.financial_engine.results_store import VersionPair
from ibi.research.fundamentals import (
    LINE_ITEMS,
    Cell,
    CellStatus,
    DerivedCell,
    FilingNotice,
    FiscalYear,
    Fundamentals,
    Source,
    filing_url,
)
from tests.integration.test_research_fundamentals import engine as engine


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs = []
        self.ids = set()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        assert tag not in {"script", "link", "img", "iframe", "object", "embed"}
        assert "src" not in attrs
        if "id" in attrs:
            assert attrs["id"] not in self.ids
            self.ids.add(attrs["id"])
        if tag == "a":
            href = attrs["href"]
            if not href.startswith(("/", "#")):
                url = urlsplit(href)
                assert (url.scheme, url.netloc) == ("https", "www.sec.gov")
                assert attrs["rel"] == "noreferrer"
            self.hrefs.append(href)


def test_complete_model_and_escaped_evidence():
    year = FiscalYear(date(2023, 10, 1), date(2024, 9, 28))
    time = datetime(2025, 1, 3, 7, 5, tzinfo=timezone(timedelta(hours=7)))
    entity = FixedUniverseEntity(42, "CIK0000000042", """A "<script>" & Co""", "FIX")
    original = Source(
        """a"<script>&""",
        "10-K",
        "tag<script>&",
        Decimal("12345678.000321"),
        time,
        1401,
        filing_url(42, 'a"<script>&', None),
        "day_conservative",
    )
    sources = [original] + [
        replace(
            original,
            fact_id=1401 + i,
            accession_number=f"fixture-{i}",
            url=filing_url(42, f"fixture-{i}", None),
        )
        for i in range(1, 7)
    ]
    notice = FilingNotice(
        "notice-42",
        "8-K",
        time.date(),
        time,
        "4.02",
        filing_url(42, "notice-42", None),
        "acceptance_timestamp",
    )
    missing = Cell(CellStatus.MISSING, reason_code="NO_DATA", detail='missing <script> & "')
    cells = [
        Cell(CellStatus.VALUE, sources[0].value, sources[0]),
        Cell(
            CellStatus.RESTATED,
            sources[1].value,
            sources[1],
            original=sources[2],
            historical_conflicts=(sources[3],),
        ),
        Cell(CellStatus.CONFLICTING, conflicting=(sources[4],)),
        Cell(CellStatus.UNVERIFIED_REVISION, evidence=(sources[5],), notices=(notice,)),
        replace(missing, evidence=(sources[6],)),
        missing,
    ]
    rows = {item.key: {year.end: cells[min(i, 5)]} for i, item in enumerate(LINE_ITEMS)}
    e = EvidenceRef(
        2981,
        "operating_cash_flow",
        "input",
        "tag<&",
        "input-42",
        "10-K",
        Decimal("-1250.0300"),
        time,
    )
    derived = DerivedCell(
        "value",
        Decimal(".12345"),
        result_id=777,
        generation_id=88,
        versions=VersionPair("v1", "p2"),
        basis_accession="basis-42",
        effective_from=time,
        revision_kind="amendment",
        evidence=(e,),
    )
    no_value = replace(
        derived,
        status="UnverifiedRevision",
        value=None,
        reason_code="UNCERTAIN",
        detail="Derived <detail>",
        notices=(notice,),
        evidence=(replace(e, fact_id=2982),),
    )
    f = Fundamentals(
        entity.entity_id,
        time,
        "2",
        [year],
        rows,
        {"ibi:gross_margin": {year.end: derived}, "ibi:free_cash_flow": {year.end: no_value}},
    )
    doc = render.company_page(entity, f)
    links = Links()
    links.feed(doc)
    assert "<script" not in doc
    for raw in [entity.canonical_name, original.tag, original.accession_number, missing.detail]:
        assert escape(raw) in doc
    for source in sources:
        assert f"<dd>{source.fact_id}</dd>" in doc and source.url in links.hrefs
    for accession in [notice.accession_number, derived.basis_accession, e.accession_number]:
        assert filing_url(42, accession, None) in links.hrefs
    for fragment in (
        "Annual basis",
        "Originally reported",
        "Conflicting evidence",
        "Supporting or revision evidence",
        "Historical disagreement (superseded)",
        "Restated (R)",
        "Conflicting",
        "Unverified revision",
        "Missing",
        "Value",
        "12.3%",
        "12,345,678.000321 USD",
        "<dd>-1,250.03</dd>",
        "2025-01-03 00:05:00 UTC",
        "day_conservative",
        "4.02",
        "777 / 88",
        "formula v1, policy p2",
        "amendment",
        "2981",
        "2982",
        "UNCERTAIN",
    ):
        assert fragment in doc
    assert "<p class=period>As of 2024-09-28</p>" in doc
    for card in doc.split("<article class=item>")[1:]:
        card = card.split("</article>")[0]
        instant = any(card.startswith(f"<h3>{item.label}<") for item in LINE_ITEMS if item.instant)
        expected = "As of 2024-09-28" if instant else "Fiscal year 2023-10-01 to 2024-09-28"
        panels = card.split("<div class=panel>")[1:]
        assert panels
        for panel in panels:
            assert f"<p class=period>{expected}</p>" in panel.split("</details>")[0]
    for cell in cells[-2:]:
        summary, panel = render._cell_html(cell, "USD").split("</summary>")
        assert "—" in summary and "Missing" in summary
        for reason in (missing.reason_code, escape(missing.detail)):
            assert reason not in summary and reason in panel.split("</details>")[0]


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("265595000000.0000000000", "265,595,000,000"),
        ("-1234567.08900", "-1,234,567.089"),
        ("0.0000000000", "0"),
        ("-0E-10", "0"),
        ("3.21E-12", "0.00000000000321"),
        ("1E+10", "10,000,000,000"),
        ("123456789012345678901.000000001234500", "123,456,789,012,345,678,901.0000000012345"),
    ],
)
def test_exact_evidence_values(raw, expected):
    assert render._exact_value(Decimal(raw)) == expected


@pytest.mark.parametrize(
    "path,expected",
    [
        ("/", 200),
        ("/companies/made-up", 404),
        ("/api/companies", 200),
        ("/healthz", 200),
        ("/api/docs", 404),
        ("/openapi.json", 200),
    ],
)
def test_headers_only_on_html(engine, path, expected):
    client = TestClient(create_app(sessionmaker(bind=engine)))
    response = client.get(path)
    assert response.status_code == expected
    if path in {"/api/docs", "/openapi.json"}:
        assert response.headers["content-type"] == "application/json"
        if path == "/openapi.json":
            assert "/api/companies" in response.json()["paths"]
    headers = {
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
        "img-src 'self' data:; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    }
    for name, value in headers.items():
        if response.headers["content-type"].startswith("text/html"):
            assert response.headers[name] == value
        else:
            assert name not in response.headers
            assert response.json() is not None


def luminance(color):
    rgb = [int(color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    r, g, b = [v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in rgb]
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def test_both_themes_meet_wcag():
    themes = re.findall(r":root\{([^}]+)\}", render._STYLE)
    assert len(themes) == 2
    for theme in themes:
        tokens = dict(re.findall(r"--([\w-]+):(#[a-f\d]{6})", theme))
        for bg, fg, minimum in [
            *(
                (bg, fg, 4.5)
                for bg in ("bg", "card")
                for fg in ("fg", "muted", "accent", "warn", "bad")
            ),
            *((bg, "line", 3) for bg in ("bg", "card")),
            ("accent", "ink", 4.5),
        ]:
            low, high = sorted([luminance(tokens[fg]), luminance(tokens[bg])])
            assert (high + 0.05) / (low + 0.05) >= minimum, (bg, fg)
