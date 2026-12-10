"""Server-render the SEC refresh feed using the research page's HTML shell."""

import re
from datetime import UTC
from html import escape

from ibi.api.render import _fields, _page, _sec_link
from ibi.core.formatting import _exact_value, _period, _utc
from ibi.research.fundamentals import FiscalYear, filing_url
from ibi.updates.model import CompanyUpdate, RunUpdate, summary_facts

_STYLE = """
.feed-intro{margin-bottom:16px}.feed-run{margin:12px 0 20px}
.feed-run>section{margin:16px 0}.feed-run .item{margin:8px 0}
.feed-run .banner{border-inline-start:4px solid var(--warn);background:var(--bg);
padding:12px;margin:10px 0;border-radius:6px}
.feed-run ul{padding-inline-start:1.2rem;margin:.35rem 0}
.feed-run h4{margin:0 0 4px}.feed-run h5{font-size:.95rem;margin:12px 0 4px}
.feed-run summary{border-top:1px solid var(--line);-webkit-tap-highlight-color:transparent}
.feed-run .period{display:block;color:var(--muted);font-size:.9rem}
.feed-run .number{display:block}
"""
_GROUPS = (
    ("changed", "Changed"),
    ("no_new_data", "No new data"),
    ("failed", "Failed"),
    ("interrupted", "Interrupted"),
    ("inconsistent", "Inconsistent"),
    ("unchanged", "Unchanged"),
)
_STATE = {"complete": "Complete", "incomplete": "Incomplete", "in_progress": "In progress"}
_NOTICE = (
    "Source: SEC EDGAR. Calculations are labelled. No market prices or valuations. "
    "Information only — not investment advice."
)


def _time(value):
    return _utc(value) if value is not None else "—"


def _text(value) -> str:
    return escape(str(value)) if value is not None else "—"


def _source(source):
    if source is None:
        return []
    digest = source.content_sha256 or ""
    sha = digest[:16] if re.fullmatch(r"[0-9a-fA-F]{64}", digest) else None
    return [
        ("Source-document ID", _text(source.id)),
        ("SHA-256 prefix", _text(sha)),
        ("Content length", _text(source.content_length)),
        ("Retrieved", _utc(source.retrieval_date)),
    ]


def _fiscal(start, end):
    period = _period(FiscalYear(start or end, end), instant=start is None)
    return period.replace("<p ", "<span ").replace("</p>", "</span>")


def _details(summary, role, fields):
    return (
        f"<details><summary>{summary}</summary>"
        f"<div class=panel>{_fields(role, fields)}</div></details>"
    )


def _fact(company, fact):
    amount = f"{_exact_value(fact.value)} {_text(fact.unit)}"
    link = (
        _sec_link(filing_url(company.ref.cik, fact.accession_number, None), fact.accession_number)
        if fact.accession_number
        else "—"
    )
    return _details(
        f"{_text(fact.line_label)}<span class=number>{amount}</span>"
        f"{_fiscal(fact.start_date, fact.period_end_date)}",
        "Reported financial fact",
        [
            ("Form", _text(fact.form_type)),
            ("Filing", link),
            ("XBRL tag", _text(fact.metric_id)),
            ("Exact value", amount),
            ("Fact ID", _text(fact.fact_id)),
            ("Public since", _time(fact.known_available_at)),
            ("Availability precision", _text(fact.availability_precision)),
            *_source(company.companyfacts_source),
        ],
    )


def _filing(company, filing):
    return _details(
        f"{_text(filing.form_type)} · {_text(filing.filing_date)} · "
        f"{_text(filing.accession_number)}",
        "New SEC filing",
        [
            ("Form", _text(filing.form_type)),
            ("Filing", _sec_link(filing.sec_url, filing.accession_number)),
            ("Filing date", _text(filing.filing_date)),
            ("Period of report", _text(filing.period_of_report)),
            ("Public since", _utc(filing.known_available_at)),
            ("Availability precision", _text(filing.availability_precision)),
            *_source(company.submissions_source),
        ],
    )


def _metric(metric):
    value = (
        f"{_exact_value(metric.value)} {_text(metric.unit)}" if metric.value is not None else "—"
    )
    return _details(
        f"<span class=badge>Calculation</span> {_text(metric.label)}"
        f"<span class=number>{value}</span>{_fiscal(metric.start_date, metric.period_end_date)}",
        "Stored metric result",
        [
            ("Status", _text(metric.status)),
            ("Reason", _text(metric.reason_code)),
            ("Generation ID", _text(metric.generation_id)),
            ("Calculation version", _text(metric.calculation_version)),
            ("Policy version", _text(metric.selection_policy_version)),
            ("Basis accession", _text(metric.basis_accession)),
        ],
    )


def _company(company: CompanyUpdate, run_id: int, *, detail: bool) -> str:
    ref = company.ref
    content = [
        f"<article class=item><h4><a href='/companies/{ref.cik}'>"
        f"{_text(ref.ticker or ref.entity_id)} · {_text(ref.name)}</a></h4>"
    ]
    if company.kind == "inconsistent":
        content.append("<p>Evidence does not match the audit record.</p>")
    if company.metrics_status == "failed":
        content.append("<p>Metric calculation failed</p>")
    if company.error_category or company.error_summary:
        content.append(f"<p>{_text(company.error_category)} · {_text(company.error_summary)}</p>")
    filing_cap, fact_cap, metric_cap = (25, 60, 60) if detail else (3, 6, 6)
    omitted = []
    for heading, noun, displayed, remaining, format_row in (
        (
            "New filings",
            "filings",
            company.filings[:filing_cap],
            len(company.filings) - filing_cap,
            lambda row: _filing(company, row),
        ),
        (
            "Key financial facts",
            "key facts",
            summary_facts(company, fact_cap),
            len(company.key_facts) - fact_cap,
            lambda row: _fact(company, row),
        ),
        (
            "Derived metrics",
            "calculations",
            company.metrics[:metric_cap],
            len(company.metrics) - metric_cap,
            _metric,
        ),
    ):
        if displayed:
            content.append(f"<h5>{heading}</h5>")
            content.extend(format_row(row) for row in displayed)
        if remaining > 0:
            omitted.append(f"{remaining:,} more {noun}")
    if omitted:
        content.append(f"<p>+{', '.join(omitted)}</p>")
        if detail:
            content.append(f"<a href='/companies/{ref.cik}'>Full history on the company page</a>")
        else:
            content.append(f"<a href='/whats-new/runs/{run_id}'>View run details</a>")
    if company.other_fact_count:
        content.append(f"<p>Additional financial facts: {company.other_fact_count:,}</p>")
    if company.large_update:
        content.append("<p>Large update. At most 2,000 fact rows were loaded.</p>")
    return "".join(content) + "</article>"


def _run_time(value):
    if value is None:
        return "—"
    utc = value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    return utc.strftime("%Y-%m-%d %H:%M UTC")


def _run(run: RunUpdate, detail: bool) -> str:
    heading = f"Refresh #{run.run_id}"
    if not detail:
        heading = f"<a href='/whats-new/runs/{run.run_id}'>{heading}</a>"
    content = [
        f"<article class='hero feed-run'><h2>{heading}</h2>"
        f"<p><span class=badge>{_STATE[run.completeness]}</span> · {_text(run.status)}</p>"
        f"<p>Trigger · {_text(run.trigger)}</p>"
        f"<p>Started {_run_time(run.started_at)}<br>Finished {_run_time(run.finished_at)}</p>"
        f"<p>planned {run.companies_planned} · reported {run.companies_total}</p>"
    ]
    affected = ", ".join(_text(ref.ticker or ref.entity_id) for ref in run.affected)
    if run.completeness != "complete":
        reasons = "".join(f"<li>{_text(reason)}</li>" for reason in run.incomplete_reasons)
        content.append(
            f"<aside class=banner><strong>{_STATE[run.completeness]} refresh history</strong>"
            f"<ul>{reasons}</ul>"
        )
        if affected:
            content.append(f"<p>Affected companies · {affected}</p>")
        content.append("</aside>")
    elif run.affected:
        noun = "company" if len(run.affected) == 1 else "companies"
        content.append(
            f"<aside class=banner>Audit history complete — {len(run.affected)} "
            f"{noun} did not refresh successfully: {affected}</aside>"
        )
    for kind, label in _GROUPS:
        companies = [company for company in run.companies if company.kind == kind]
        if companies:
            content.append(f"<section><h3>{label}</h3>")
            if kind == "unchanged":
                tickers = (_text(c.ref.ticker or c.ref.entity_id) for c in companies)
                content.append(f"<p>{', '.join(tickers)}</p>")
                for company in companies:
                    if company.metrics or company.metrics_status == "failed":
                        content.append(_company(company, run.run_id, detail=detail))
            else:
                content.extend(
                    _company(company, run.run_id, detail=detail) for company in companies
                )
            content.append("</section>")
    return "".join(content) + "</article>"


def page(runs: list[RunUpdate], *, detail: bool = False) -> str:
    return _page(
        "What’s New",
        (
            "<div class=feed-intro><h1>What’s New</h1>"
            f"<p class=muted>{_NOTICE}</p></div>"
            + ("<a href='/whats-new'>All refreshes</a>" if detail else "")
            + ("".join(_run(run, detail) for run in runs) or "<p>No refresh runs yet.</p>")
        ),
        style=_STYLE,
    )


def not_found() -> str:
    return _page(
        "Refresh run not found",
        "<h1>Refresh run not found</h1><a href='/whats-new'>All refreshes</a>",
    )
