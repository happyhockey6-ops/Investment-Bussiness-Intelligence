"""Immutable views of stored refresh evidence."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from ibi.research.fundamentals import LINE_ITEMS


@dataclass(frozen=True, slots=True)
class CompanyRef:
    cik: int
    entity_id: str
    ticker: str | None
    name: str


@dataclass(frozen=True, slots=True)
class SourceRef:
    id: int
    source_url: str | None
    retrieval_date: datetime
    content_sha256: str | None
    content_length: int | None


@dataclass(frozen=True, slots=True)
class FilingChange:
    accession_number: str
    form_type: str
    filing_date: date
    period_of_report: date | None
    known_available_at: datetime
    availability_precision: str
    sec_url: str
    source_document_id: int


@dataclass(frozen=True, slots=True)
class FactChange:
    fact_id: int
    metric_id: str
    line_label: str
    unit: str
    value: Decimal
    start_date: date | None
    period_end_date: date
    accession_number: str | None
    form_type: str | None
    known_available_at: datetime
    availability_precision: str
    source_document_id: int


@dataclass(frozen=True, slots=True)
class MetricChange:
    metric_id: str
    label: str
    generation_id: int
    status: str
    value: Decimal | None
    unit: str
    start_date: date | None
    period_end_date: date
    reason_code: str | None
    basis_accession: str | None
    calculation_version: str
    selection_policy_version: str


@dataclass(frozen=True, slots=True)
class CompanyUpdate:
    ref: CompanyRef
    kind: Literal["changed", "no_new_data", "unchanged", "failed", "interrupted", "inconsistent"]
    item_id: int
    filings: tuple[FilingChange, ...]
    key_facts: tuple[FactChange, ...]
    other_fact_count: int
    metrics: tuple[MetricChange, ...]
    metrics_status: str
    error_category: str | None
    error_summary: str | None
    submissions_disposition: str
    companyfacts_disposition: str
    submissions_source: SourceRef | None
    companyfacts_source: SourceRef | None
    large_update: bool = False


@dataclass(frozen=True, slots=True)
class RunUpdate:
    run_id: int
    started_at: datetime
    finished_at: datetime | None
    status: str
    trigger: str
    completeness: Literal["complete", "incomplete", "in_progress"]
    companies_planned: int
    companies_total: int
    abort_reason: str | None
    incomplete_reasons: tuple[str, ...]
    affected: tuple[CompanyRef, ...]
    companies: tuple[CompanyUpdate, ...]


def summary_facts(company: CompanyUpdate, n: int) -> tuple[FactChange, ...]:
    """Return the newest key facts with statement order breaking date ties."""
    ranks: dict[str, int] = {}
    for rank, line in enumerate(LINE_ITEMS):
        for tag in line.tags:
            ranks.setdefault(tag, rank)
    return tuple(
        sorted(
            company.key_facts,
            key=lambda fact: (
                -fact.period_end_date.toordinal(),
                ranks.get(fact.metric_id, len(LINE_ITEMS)),
                fact.fact_id,
            ),
        )[: max(0, n)]
    )
