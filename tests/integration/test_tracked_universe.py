"""Exercise the universe CLI using migrated SQLite and PostgreSQL databases."""

from functools import partial

import pytest
from alembic import command
from sqlalchemy import inspect
from sqlalchemy.orm import sessionmaker

from ibi import universe
from ibi.core.maintenance import maintenance
from ibi.db import base
from ibi.db.models import EntityRecord, SourceDocumentRecord, TrackedCompanyRecord
from tests.integration.test_security_listings import all_rows, payload, refresh
from tests.integration.test_security_listings import database as database


@pytest.fixture
def engine(database, monkeypatch, tmp_path):
    engine, _, _ = database
    monkeypatch.setattr(base, "_SessionFactory", sessionmaker(bind=engine))
    path = tmp_path / "lock"
    path.mkdir()
    monkeypatch.setattr(universe, "maintenance", partial(maintenance, path))
    return engine


def tracked(engine):
    return all_rows(engine, TrackedCompanyRecord)


def test_latest_snapshot_exact_resolution_and_lifecycle(database, engine, capsys):
    old = refresh(database, payload([[1, "First", "OLD", "NYSE"]]))
    assert universe.main(["add", "old", "--note", "watch"]) == 0
    (first,) = tracked(engine)
    assert first.source_document_id == old.source_document_id
    new = refresh(
        database,
        payload(
            [
                [1, "First renamed", "NEW", "NYSE"],
                [2, "Second", "AMB", "NYSE"],
                [3, "Third", "AMB", "NYSE"],
            ]
        ),
        step=1,
    )
    assert universe.main(["add", "old"]) == 2
    assert "newest SEC snapshot" in capsys.readouterr().err
    assert universe.main(["remove", "AMB"]) == 2
    assert "CIK0000000002" in capsys.readouterr().err
    assert universe.main(["add", "CIK1", "--note", "ignored"]) == 0
    assert tracked(engine) == [first]
    assert universe.main(["remove", "new"]) == 0
    (removed,) = tracked(engine)
    assert not removed.active and removed.deactivated_at == removed.updated_at
    capsys.readouterr()
    assert universe.main(["list"]) == 0
    assert capsys.readouterr().out == ""
    assert universe.main(["list", "--all"]) == 0
    assert "inactive" in capsys.readouterr().out
    assert universe.main(["add", "1"]) == 0
    (current,) = tracked(engine)
    assert current.active and current.deactivated_at is None
    assert current.ticker == "NEW" and current.name == "First renamed"
    assert current.source_document_id == new.source_document_id
    assert current.added_at == first.added_at and current.note == "watch"
    assert all_rows(engine, EntityRecord) == []


def test_cap_and_note_validation(database, engine):
    refresh(database, payload([[n, f"Company {n}", f"C{n}", "NYSE"] for n in range(1, 52)]))
    assert universe.main(["add", "C1", "--note", "x" * 201]) == 2
    for n in range(1, 51):
        assert universe.main(["add", str(n)]) == 0
    before = tracked(engine)
    assert len(before) == 50
    assert universe.main(["add", "C51"]) == 2
    assert universe.main(["add", "1"]) == 0
    assert tracked(engine) == before
    assert universe.main(["remove", "1"]) == 0
    assert universe.main(["add", "C51"]) == 0
    assert universe.main(["add", "1"]) == 2
    assert sum(row.active for row in tracked(engine)) == 50


def test_busy_lock_before_database_access(database, engine, monkeypatch):
    refresh(database)
    assert universe.main(["add", "AAPL"]) == 0
    before = tracked(engine)

    def forbidden():
        pytest.fail("mutation attempted to open a database session while locked")

    monkeypatch.setattr(universe, "session_scope", forbidden)
    with universe.maintenance():
        assert universe.main(["add", "MSFT"]) == 75
        assert universe.main(["remove", "AAPL"]) == 75
        assert universe.main(["list"]) == 0
    assert tracked(engine) == before


def test_migration_round_trip_preserves_listing_evidence(database, engine):
    refresh(database)
    assert universe.main(["add", "AAPL"]) == 0
    docs = all_rows(engine, SourceDocumentRecord)
    _, config, _ = database
    command.downgrade(config, "b4f765e69102")
    assert not inspect(engine).has_table("tracked_companies")
    command.upgrade(config, "head")
    assert tracked(engine) == []
    assert all_rows(engine, SourceDocumentRecord) == docs
    command.check(config)
