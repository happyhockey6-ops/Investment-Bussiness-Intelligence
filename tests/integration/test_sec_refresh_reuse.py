"""Offline refresh scenarios on both supported databases."""

import copy
from pathlib import Path

import pytest
from sqlalchemy import update

from ibi.data_engine.sec_edgar import ingest
from ibi.db.models import SourceDocumentRecord
from tests.integration.test_sec_edgar_integrity import COMPANIES, state
from tests.integration.test_sec_edgar_integrity import batch as batch

company = COMPANIES[0]


def run(batch, **kwargs):
    result = ingest.run_ingestion(batch.settings, [company], skip_unchanged=True, **kwargs).results[
        0
    ]
    assert result.status == "success", result.error
    return result


def test_identical_no_parsing_or_writes(batch, monkeypatch):
    first = run(batch)
    before = state(batch, company.entity_id)
    root = Path(batch.settings.raw_data_dir)
    files = set(root.rglob("*.json"))

    def forbidden(*args, **kwargs):
        pytest.fail("unchanged bytes reached decoder or parser")

    monkeypatch.setattr(ingest, "_decode_body", forbidden)
    monkeypatch.setattr(ingest, "_parse_rows", forbidden)
    second = run(batch, build_metrics=True)
    assert len(second.metric_builds) == 2
    assert run(batch, build_metrics=True).metric_builds == {}
    assert state(batch, company.entity_id) == before
    assert files == set(root.rglob("*.json"))
    for label, outcome in second.snapshots.items():
        assert outcome.disposition == "unchanged"
        assert outcome.source_document_id == first.snapshots[label].source_document_id


@pytest.mark.parametrize(
    "damage", ["deleted", "truncated", "tampered", "symlink", "escaped", "legacy"]
)
def test_unusable_baseline(batch, tmp_path, damage):
    first = run(batch)
    row = next(
        r for r in state(batch, company.entity_id)["sources"] if "submissions_" in r.content_ref
    )
    path = Path(row.content_ref)
    raw = path.read_bytes()
    outside = tmp_path / "outside.json"
    outside.write_bytes(raw)
    if damage in ("escaped", "legacy"):
        fields = {"content_ref": str(outside)} if damage == "escaped" else {"content_sha256": None}
        with batch.engine.begin() as conn:
            conn.execute(
                update(SourceDocumentRecord)
                .where(SourceDocumentRecord.id == row.id)
                .values(**fields)
            )
    else:
        path.unlink()
        if damage == "symlink":
            path.symlink_to(outside)
        elif damage != "deleted":
            path.write_bytes(raw[:-1] if damage == "truncated" else b"x" * len(raw))
    result = run(batch)
    outcome = result.snapshots["submissions"]
    assert outcome.disposition == ("archived" if damage == "legacy" else "baseline_unusable")
    assert outcome.source_document_id != first.snapshots["submissions"].source_document_id
    assert result.source_documents_written == 1
    assert run(batch).source_documents_written == 0


def test_mixed_and_historical_versions(batch):
    first = run(batch)
    docs = batch.connector.payloads[company.entity_id]
    docs["submissions"]["fixture_revision"] = 2
    changed = run(batch)
    assert changed.snapshots["companyfacts"].disposition == "unchanged"
    del docs["submissions"]["fixture_revision"]
    reverted = run(batch).snapshots["submissions"]
    assert reverted.disposition == "archived"
    assert reverted.sha256 == first.snapshots["submissions"].sha256
    assert reverted.source_document_id != first.snapshots["submissions"].source_document_id
    tags = docs["companyfacts"]["facts"]["us-gaap"]
    tags["OtherAssets"] = copy.deepcopy(tags["Assets"])
    mixed = run(batch)
    assert mixed.facts_written == 1 and mixed.filings_skipped_existing == mixed.filings_written == 0
    assert mixed.snapshots["submissions"].disposition == "unchanged"
    other = COMPANIES[1]
    batch.connector.payloads[other.entity_id] = copy.deepcopy(docs)
    legacy = ingest.run_ingestion(batch.settings, [other]).results[0]
    assert legacy.status == "success"

    def availability(entity):
        return {
            r.metric_id: (r.known_available_at, r.availability_precision)
            for r in state(batch, entity)["facts"]
        }

    assert availability(company.entity_id) == availability(other.entity_id)


def test_injected_client_and_unavailable_outcomes(batch, monkeypatch):
    import json

    from ibi.core.types import Unknown
    from ibi.data_engine.sec_edgar.connector import SecEdgarConnector

    monkeypatch.setattr(ingest, "SecEdgarConnector", SecEdgarConnector)

    class Client:
        def get_bytes(self, url):
            if "companyfacts" in url:
                return Unknown(reason="fixture 404")
            return json.dumps(batch.connector.payloads[company.entity_id]["submissions"]).encode()

    client = Client()
    run(batch, client=client)
    result = run(batch, client=client)
    assert result.snapshots["submissions"].disposition == "unchanged"
    unavailable = result.snapshots["companyfacts"]
    assert unavailable.disposition == "unavailable"
    assert unavailable.source_document_id is unavailable.sha256 is unavailable.byte_length is None
    assert unavailable.url.endswith(company.entity_id + ".json")


def test_retry_only_missing_metric(batch):
    from sqlalchemy.orm import Session

    from ibi.financial_engine import results_store

    run(batch)
    with Session(batch.engine) as session, session.begin():
        results_store.build_generation(
            session, company.entity_id, "ibi:gross_margin", results_store.VersionPair("1", "1")
        )
    assert set(run(batch, build_metrics=True).metric_builds) == {"ibi:free_cash_flow"}
