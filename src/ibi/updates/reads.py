"""Load audited updates without rebuilding any financial results."""

from collections import defaultdict
from collections.abc import Collection

from sqlalchemy import case, func, select, tuple_
from sqlalchemy.orm import Session

from ibi.data_engine.sec_edgar.refresh import refresh_run_complete
from ibi.db.models import (
    FilingRecord,
    FinancialDataPointRecord,
    MetricResultRecord,
    RefreshItemRecord,
    RefreshMetricCheckRecord,
    RefreshRunRecord,
    SourceDocumentRecord,
    TrackedCompanyRecord,
)
from ibi.research.fundamentals import DERIVED_METRICS, LINE_ITEMS, filing_url
from ibi.updates.model import (
    CompanyRef,
    CompanyUpdate,
    FactChange,
    FilingChange,
    MetricChange,
    RunUpdate,
    SourceRef,
)

_ARCHIVED = {"archived", "baseline_unusable"}
FACT_LIMIT = 2_000
_TAGS: dict[str, tuple[int, str]] = {}
for index, line in enumerate(LINE_ITEMS):
    for tag in line.tags:
        _TAGS.setdefault(tag, (index, line.label))
_METRICS = dict(DERIVED_METRICS)


def _committed(item):
    return item.status in {"changed", "unchanged"} or (
        item.status == "failed" and item.failure_stage == "metrics"
    )


def _fact_rows(session, item):
    fact = FinancialDataPointRecord
    if (
        item.companyfacts_disposition not in _ARCHIVED
        or item.companyfacts_source_document_id is None
    ):
        return 0, []
    # The window count includes rows beyond the cap. Sort key facts first so
    # unrelated tags cannot crowd out the figures we display.
    rows = session.execute(
        select(fact, func.count().over())
        .where(
            fact.entity_id == item.entity_id,
            fact.source_document_id == item.companyfacts_source_document_id,
        )
        .order_by(
            case(
                {tag: rank for tag, (rank, _) in _TAGS.items()},
                value=fact.metric_id,
                else_=len(LINE_ITEMS),
            ),
            fact.period_end_date.desc(),
            fact.id,
        )
        .limit(FACT_LIMIT)
    ).all()
    return (rows[0][1], [row for row, _ in rows]) if rows else (0, [])


def _filing_views(session, items):
    ids = {
        i.submissions_source_document_id for i in items if i.submissions_disposition in _ARCHIVED
    }
    grouped = defaultdict(list)
    filing = FilingRecord
    if ids:
        for row in session.scalars(
            select(filing)
            .where(filing.source_document_id.in_(ids))
            .order_by(filing.filing_date.desc(), filing.accession_number)
        ):
            grouped[row.source_document_id, row.entity_id].append(row)
    return grouped


def _metric_views(session, run_id):
    check, result, item = RefreshMetricCheckRecord, MetricResultRecord, RefreshItemRecord
    grouped = defaultdict(list)
    for item_id, row in session.execute(
        select(check.item_id, result)
        .join(item, item.id == check.item_id)
        .join(
            result,
            (result.generation_id == check.generation_id)
            & (result.metric_id == check.metric_id)
            & (result.entity_id == item.entity_id),
        )
        .where(item.run_id == run_id, check.outcome == "created", result.metric_id.in_(_METRICS))
        .order_by(
            result.period_end_date.desc(),
            result.metric_id,
            result.generation_id,
            result.effective_from,
            result.id,
        )
    ):
        grouped[item_id].append(
            MetricChange(
                row.metric_id,
                _METRICS[row.metric_id],
                row.generation_id,
                row.status,
                row.value,
                row.unit,
                row.start_date,
                row.period_end_date,
                row.reason_code,
                row.basis_accession,
                row.calculation_version,
                row.selection_policy_version,
            )
        )
    return grouped


def _zero_write_mismatches(session, rows):
    items = [
        row for row, _ in rows if _committed(row) and row.facts_written + row.filings_written == 0
    ]
    inconsistent = set()
    for model, endpoint in (
        (FinancialDataPointRecord, "companyfacts"),
        (FilingRecord, "submissions"),
    ):
        links = defaultdict(set)
        for item in items:
            document = getattr(item, f"{endpoint}_source_document_id")
            if document is not None and getattr(item, f"{endpoint}_disposition") in _ARCHIVED:
                links[document, item.entity_id].add(item.id)
        if links:
            key = (model.source_document_id, model.entity_id)
            counts = session.execute(
                select(*key, func.count()).where(tuple_(*key).in_(list(links))).group_by(*key)
            )
            for document, entity, count in counts:
                if count:
                    inconsistent.update(links[document, entity])
    return inconsistent


def _company(session, item, ref, sources, filings_by_source, metrics, zero_write_mismatches):
    filings, facts, other, large = (), (), 0, False
    submissions = sources.get(item.submissions_source_document_id)
    companyfacts = sources.get(item.companyfacts_source_document_id)
    if not _committed(item):
        kind = "failed" if item.status == "failed" else "interrupted"
    elif item.facts_written + item.filings_written > 0:
        fact_count, rows = _fact_rows(session, item)
        filed = (
            filings_by_source[item.submissions_source_document_id, item.entity_id]
            if item.submissions_disposition in _ARCHIVED
            else []
        )
        if (
            any(f.value is None for f in rows if f.metric_id in _TAGS)
            or fact_count != item.facts_written
            or len(filed) != item.filings_written
            or (item.companyfacts_disposition in _ARCHIVED and companyfacts is None)
            or (item.submissions_disposition in _ARCHIVED and submissions is None)
        ):
            kind = "inconsistent"
        else:
            kind = "changed"
            filings = tuple(
                FilingChange(
                    f.accession_number,
                    f.form_type,
                    f.filing_date,
                    f.period_of_report,
                    f.known_available_at,
                    f.availability_precision,
                    filing_url(ref.cik, f.accession_number, f.primary_document),
                    f.source_document_id,
                )
                for f in filed
            )
            facts = tuple(
                FactChange(
                    f.id,
                    f.metric_id,
                    _TAGS[f.metric_id][1],
                    f.unit,
                    f.value,
                    f.start_date,
                    f.period_end_date,
                    f.accession_number,
                    f.source_form_type,
                    f.known_available_at,
                    f.availability_precision,
                    f.source_document_id,
                )
                for f in rows
                if f.metric_id in _TAGS
            )
            other = item.facts_written - len(facts)
            large = item.facts_written > FACT_LIMIT
    elif item.id in zero_write_mismatches:
        kind = "inconsistent"
    else:
        kind = (
            "no_new_data"
            if _ARCHIVED.intersection((item.submissions_disposition, item.companyfacts_disposition))
            else "unchanged"
        )
    return CompanyUpdate(
        ref,
        kind,
        item.id,
        filings,
        facts,
        other,
        tuple(metrics[item.id]) if _committed(item) and kind != "inconsistent" else (),
        item.metrics_status,
        item.error_category,
        item.error_summary,
        item.submissions_disposition,
        item.companyfacts_disposition,
        submissions,
        companyfacts,
        large,
    )


def _load(session, run, ciks):
    item = RefreshItemRecord
    rows = session.execute(
        select(item, TrackedCompanyRecord.name)
        .outerjoin(TrackedCompanyRecord, TrackedCompanyRecord.cik == item.cik)
        .where(item.run_id == run.id)
        .order_by(item.cik)
    ).all()
    source_ids = {
        i
        for row, _ in rows
        for i in (
            row.submissions_source_document_id,
            row.companyfacts_source_document_id,
        )
        if i is not None
    }
    sources = (
        {
            d.id: SourceRef(
                d.id, d.source_url, d.retrieval_date, d.content_sha256, d.content_length
            )
            for d in session.scalars(
                select(SourceDocumentRecord).where(SourceDocumentRecord.id.in_(source_ids))
            )
        }
        if source_ids
        else {}
    )
    filings = _filing_views(
        session, [r for r, _ in rows if _committed(r) and (r.facts_written + r.filings_written > 0)]
    )
    metrics = _metric_views(session, run.id)
    zero_write_mismatches = _zero_write_mismatches(session, rows)
    companies = tuple(
        _company(
            session,
            row,
            CompanyRef(row.cik, row.entity_id, row.ticker, name or row.entity_id),
            sources,
            filings,
            metrics,
            zero_write_mismatches,
        )
        for row, name in rows
    )
    reasons = []
    if run.status in {"failed", "abandoned"}:
        reasons.append(f"Run status: {run.status}.")
    if run.abort_reason:
        reasons.append(f"Abort reason: {run.abort_reason}.")
    if missing := run.companies_planned - len(rows):
        reasons.append(
            f"Planned companies without audit items: {missing}."
            if missing > 0
            else "Audit item count exceeds the planned count."
        )
    if run.companies_total != len(rows):
        reasons.append("Reported company count does not match the audit items.")
    for status, message in (
        ("running", "Audit items still running."),
        ("interrupted", "Interrupted audit items."),
    ):
        if any(row.status == status for row, _ in rows):
            reasons.append(message)
    for status in ("pending", "interrupted"):
        if any(row.metrics_status == status for row, _ in rows):
            reasons.append(f"Metric processing {status}.")
    inconsistent = any(c.kind == "inconsistent" for c in companies)
    if inconsistent:
        reasons.append("Evidence does not match the audit record.")
    complete = refresh_run_complete(session, run.id) and not inconsistent
    completeness = (
        "in_progress" if run.status == "running" else ("complete" if complete else "incomplete")
    )
    if completeness != "complete" and ciks is not None:
        reasons.append(
            "Company filter applies to display only. Completeness covers the entire run."
        )
    affected = tuple(
        c.ref
        for c, (row, _) in zip(companies, rows, strict=True)
        if c.kind in {"failed", "interrupted", "inconsistent"}
        or row.status == "failed"
        or row.metrics_status in {"pending", "interrupted"}
    )
    return RunUpdate(
        run.id,
        run.started_at,
        run.finished_at,
        run.status,
        run.trigger,
        completeness,
        run.companies_planned,
        run.companies_total,
        run.abort_reason,
        tuple(reasons),
        affected,
        tuple(c for c in companies if ciks is None or c.ref.cik in ciks),
    )


def load_runs(
    session: Session,
    *,
    limit: int = 20,
    after_run_id: int | None = None,
    company_ciks: Collection[int] | None = None,
) -> list[RunUpdate]:
    query = select(RefreshRunRecord)
    if after_run_id is None:
        query = query.order_by(RefreshRunRecord.id.desc())
    else:
        query = query.where(RefreshRunRecord.id > after_run_id).order_by(RefreshRunRecord.id)
    with session.no_autoflush:
        return [_load(session, run, company_ciks) for run in session.scalars(query.limit(limit))]


def load_run(
    session: Session,
    run_id: int,
    *,
    company_ciks: Collection[int] | None = None,
) -> RunUpdate | None:
    with session.no_autoflush:
        run = session.get(RefreshRunRecord, run_id)
        return _load(session, run, company_ciks) if run is not None else None
