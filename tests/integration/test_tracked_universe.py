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
    assert universe.main(["add", "AMB"]) == 2
    assert "CIK0000000002" in capsys.readouterr().err
    assert universe.main(["add", "CIK1", "--note", "ignored"]) == 0
    assert tracked(engine) == [first]
    assert universe.main(["remove", "old"]) == 0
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


@pytest.fixture
def remove_only(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("removal consulted the SEC listings resolver")

    monkeypatch.setattr(universe, "resolve_ticker", forbidden)


@pytest.mark.parametrize("identifier", ["7", "cIk0000000007", "  brk-b "])
def test_remove_disappeared_company(database, engine, capsys, request, identifier):
    refresh(database, payload([[7, "Original", "BRK.B", "NYSE"]]))
    assert universe.main(["add", "7", "--note", "preserve me"]) == 0
    (before,) = tracked(engine)
    refresh(database, payload([[9, "Other", "OTHER", "NYSE"]]), step=1)
    request.getfixturevalue("remove_only")

    capsys.readouterr()
    assert universe.main(["remove", identifier]) == 0
    assert "Deactivated BRK.B (CIK0000000007)" in capsys.readouterr().out
    (after,) = tracked(engine)
    assert not after.active and after.deactivated_at == after.updated_at
    for field in ("cik", "entity_id", "ticker", "name", "source_document_id", "note", "added_at"):
        assert getattr(after, field) == getattr(before, field)
    assert universe.main(["remove", identifier]) == 0
    assert "Already untracked: BRK.B (CIK0000000007)" in capsys.readouterr().out
    assert tracked(engine) == [after]


def test_remove_reassigned_ticker(database, engine, capsys, request):
    refresh(database, payload([[7, "Original", "SAME", "NYSE"]]))
    assert universe.main(["add", "SAME"]) == 0
    refresh(database, payload([[9, "New issuer", "SAME", "NYSE"]]), step=1)
    request.getfixturevalue("remove_only")
    capsys.readouterr()
    assert universe.main(["remove", "SAME"]) == 0
    assert "Deactivated SAME (CIK0000000007)" in capsys.readouterr().out
    (row,) = tracked(engine)
    assert row.cik == 7 and not row.active


def test_remove_ambiguous_active_stored_ticker(database, engine, capsys, request):
    refresh(database, payload([[7, "First", "BRK.B", "NYSE"], [9, "Second", "BRK-B", "NYSE"]]))
    assert universe.main(["add", "7"]) == 0
    assert universe.main(["add", "9"]) == 0
    request.getfixturevalue("remove_only")
    before = tracked(engine)
    assert universe.main(["remove", "brk-b"]) == 2
    error = capsys.readouterr().err
    assert "CIK0000000007" in error and "CIK0000000009" in error
    assert tracked(engine) == before
    assert universe.main(["remove", "7"]) == 0
    assert universe.main(["remove", "brk.b"]) == 0
    assert not any(row.active for row in tracked(engine))


def test_remove_never_tracked(engine, capsys, remove_only):
    for query in ("7", "CIK0000000007", "BRK.B"):
        assert universe.main(["remove", query]) == 2
        assert "not tracked" in capsys.readouterr().err
    assert tracked(engine) == []


def test_note_control_characters_and_trimmed_length(database, engine, capsys):
    refresh(database)
    for char in ("\n", "\t", "\x1b", "\x00", "\x85", "\x7f"):
        assert universe.main(["add", "AAPL", "--note", f"valid{char}"]) == 2
        assert "control characters" in capsys.readouterr().err
    assert universe.main(["add", "AAPL", "--note", " " + "é" * 201]) == 2
    assert tracked(engine) == []
    assert universe.main(["add", "AAPL", "--note", " " + "é" * 200 + " "]) == 0
    assert tracked(engine)[0].note == "é" * 200
    assert universe.main(["remove", "AAPL"]) == 0
    assert universe.main(["add", "AAPL", "--note", "   "]) == 0
    assert tracked(engine)[0].note is None
