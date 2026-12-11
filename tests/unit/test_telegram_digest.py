"""Pure bounded rendering with synthetic companies well beyond today's universe."""

from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from ibi.telegram.digest import FOOTER, PRICES, digest, parts
from ibi.updates.model import CompanyRef, CompanyUpdate, FactChange, FilingChange, RunUpdate

DAY = date(2026, 1, 1)
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def company(number, *, name="Fixture", ticker=None):
    ref = CompanyRef(number, f"CIK{number:010d}", ticker or f"TICKER{number:05d}", name)
    accession = f"{number:010d}-26-000001"
    filing = FilingChange(
        accession,
        "10-K",
        DAY,
        DAY,
        NOW,
        "acceptance_timestamp",
        f"https://www.sec.gov/Archives/edgar/data/{number}/{number:010d}26000001/index.htm",
        1,
    )
    fact = FactChange(
        1,
        'us-gaap:<b>&"',
        "Revenue",
        'USD & "<b>"',
        Decimal("12000.125000"),
        None,
        DAY,
        accession,
        "10-K",
        NOW,
        "acceptance_timestamp",
        1,
    )
    return CompanyUpdate(
        ref,
        "changed",
        number,
        (filing,),
        (fact,),
        0,
        (),
        "built",
        None,
        None,
        "archived",
        "archived",
        None,
        None,
    )


def run(number, companies=(), reason=None):
    return RunUpdate(
        number,
        NOW,
        NOW,
        "failed" if reason else "succeeded",
        "manual",
        "incomplete" if reason else "complete",
        len(companies),
        len(companies),
        None,
        (reason,) if reason else (),
        (),
        tuple(companies),
    )


@pytest.mark.parametrize("scenario", ["50-rich", "1000", "long-protected"])
def test_message_budget_and_determinism(scenario):
    if scenario == "50-rich":
        runs = [
            run(
                1,
                [
                    replace(c, key_facts=c.key_facts * 30)
                    for c in (company(i, name="Long fixture " * 12) for i in range(1, 51))
                ],
            )
        ]
    elif scenario == "1000":
        runs = [
            run(i, [company(n) for n in range(1 + 75 * (i - 1), 1 + min(1000, 75 * i))])
            for i in range(1, 15)
        ]
    else:
        runs = [
            run(i, reason=("Audit unavailable " * 900) + f"REASON-END-{i}") for i in range(1, 15)
        ]

    notices = (
        "Refresh #99 is still in progress; it will be reported once finished.",
        "OLD: not a tracked company",
        "Refresh history is out of order: run #99 is still running",
    )
    output = digest(runs, DAY, "America/Bogota", notices=notices)
    assert output == digest(runs, DAY, "America/Bogota", notices=notices)
    messages, _, included = output
    assert len(messages) <= 10 and all(len(m.encode("utf-16-le")) <= 8192 for m in messages)
    text = "\n".join(messages)
    assert text.endswith(f"{PRICES}\n{FOOTER}")
    assert all(notice in text for notice in notices)
    for i in range(1, included + 1):
        assert f"Refresh #{i} · " in text
        if scenario == "long-protected":
            assert f"REASON-END-{i}" in text
    if included < len(runs):
        assert f"{len(runs) - included} more refresh runs pending" in text
    if scenario == "1000":
        assert "companies — see What's New" in text
    assert parts(["x" * 4096, "y"]) == ["x" * 4096, "y"]


def test_escaping_and_only_sec_links():
    first = company(1, ticker='T<b>&"', name='N<b>&" https://private.invalid/test')
    bad = replace(first.filings[0], sec_url="https://private.invalid/test")
    model = replace(first, filings=(*first.filings, bad))
    notices = ()
    messages, receipts, included = digest(
        [run(1, (model,), reason='Error "<b>" & https://private.invalid')],
        DAY,
        "UTC",
        notices=notices,
    )
    text = "\n".join(messages)
    assert "&lt;b&gt;&amp;&quot;" in text and "USD &amp; &quot;&lt;b&gt;&quot;" in text
    assert "12,000.125" in text and "<b>" not in text and "private.invalid" not in text
    assert "https://www.sec.gov/Archives/" in text and "SEC link unavailable" in text
    assert receipts == [first.filings[0].accession_number] and included == 1
