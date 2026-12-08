"""Render only evidenced filings and stored calculations that fit in this delivery."""

from datetime import timedelta
from html import escape
from urllib.parse import quote

from sqlalchemy import select

from ibi.core.epistemics import EpistemicLabel
from ibi.data_engine.sec_edgar.listings import Listing, resolve_ticker
from ibi.db.models import FilingRecord, SourceDocumentRecord, TelegramDelivery
from ibi.financial_engine.results_store import filing_calculations
from ibi.research.fundamentals import filing_url

UNAVAILABLE = "Unavailable or unverified"
PRICES = "Market prices and valuation: not available (no price data source yet)."
FOOTER = (
    "Source: SEC EDGAR. Information only — not investment advice. No buy/sell signals or rankings."
)
NO_NEWS = "No new verified SEC filings for your watchlist"


def safe(value):
    return escape(" ".join(str(value).split()))


def label(value):
    # Listing names and symbols come from external text columns without length limits.
    text = " ".join(value.split())
    return safe(text[:128] + ("…" if len(text) > 128 else ""))


def parts(lines):
    messages = []
    for line in lines:
        if len(line.encode("utf-16-le")) > 8192:
            raise ValueError("Oversize digest line")
        merged = messages[-1] + "\n" + line if messages else line
        if messages and len(merged.encode("utf-16-le")) <= 8192:
            messages[-1] = merged
        else:
            messages.append(line)
    return messages


def resolve_watchlist(session, settings):
    return {q: resolve_ticker(session, q) for q in settings.telegram_watchlist.split(",")}


def digest(session, settings, day, now, fingerprint, failures, *, listings=None):
    companies = {}
    unavailable = [f"{safe(q)}: SEC refresh failed; showing last stored data" for q in failures]
    if listings is None:
        listings = resolve_watchlist(session, settings)
    for q, listing in listings.items():
        if isinstance(listing, Listing):
            companies.setdefault(listing.entity_id, listing)
        else:
            unavailable.append(f"{safe(q)}: exact SEC listing unavailable or conflicting")
    filings = session.execute(
        select(FilingRecord, SourceDocumentRecord)
        .outerjoin(SourceDocumentRecord, FilingRecord.source_document_id == SourceDocumentRecord.id)
        .where(
            FilingRecord.entity_id.in_(companies),
            FilingRecord.filing_date.between(
                day - timedelta(days=settings.telegram_lookback_days - 1), day
            ),
            FilingRecord.known_available_at <= now,
            FilingRecord.accession_number.not_in(
                select(TelegramDelivery.accession_number).where(
                    TelegramDelivery.chat_fingerprint == fingerprint
                )
            ),
        )
        .order_by(FilingRecord.filing_date, FilingRecord.accession_number)
    ).all()
    verified = []
    for f, source in filings:
        if source and source.source == "SEC EDGAR" and (source.content_sha256 or "").strip():
            verified.append(f)
        else:
            unavailable.append(
                f"{label(companies[f.entity_id].ticker)} {safe(f.accession_number)}"
                " — filing provenance unverified"
            )
    # Reserve space for mandatory notices even with a large unverified backlog.
    notices = []
    for item in unavailable:
        if len(parts([*notices, item])) > 4:
            notices.append(f"{len(unavailable) - len(notices)} additional unavailable items")
            break
        notices.append(item)
    unavailable = notices
    facts, metrics, accessions = [], [], []
    deferred = "Additional verified filings deferred to a later digest."

    def render(pending):
        lines = (
            [
                "Confirmed facts (SEC)",
                *facts,
                "Calculated metrics",
                *(metrics or ["No eligible stored calculations."]),
            ]
            if facts
            else (["Verified SEC filings pending delivery"] if pending else [NO_NEWS])
        )
        return parts(
            [*lines, UNAVAILABLE, *unavailable, *([deferred] if pending else []), PRICES, FOOTER]
        )

    for index, f in enumerate(verified):
        company = companies[f.entity_id]
        url = filing_url(
            company.cik,
            f.accession_number,
            quote(f.primary_document, safe="/") if f.primary_document else None,
        )
        if len(safe(url).encode("utf-16-le")) > 8192:
            # SEC's filing index is a verified source even for an oversized document URL.
            url = filing_url(company.cik, f.accession_number, None)
        facts.append(
            f"{label(company.name)} ({label(company.ticker)}) · {safe(f.form_type)} · "
            f"{f.filing_date} · {safe(f.accession_number)}"
        )
        facts.append(safe(url))
        start = len(metrics)
        for metric, value, unit, end, version in filing_calculations(
            session, f.entity_id, f.accession_number, now
        ):
            metrics.append(
                f"{label(company.ticker)} {safe(f.accession_number)} · {safe(metric)} · "
                f"{value} {safe(unit)} · period end {end} · version {safe(version)} · "
                f"{EpistemicLabel.CALCULATION.value}"
            )
        if len(render(index + 1 < len(verified))) > 10:
            del facts[-2:]
            del metrics[start:]
            break
        accessions.append(f.accession_number)
    return render(len(accessions) < len(verified)), accessions
