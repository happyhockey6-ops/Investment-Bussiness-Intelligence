"""Manage tracked companies using the latest local SEC listings."""

import argparse
import json
import sys
from datetime import UTC, datetime

from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from ibi.core.maintenance import maintenance
from ibi.core.types import ConflictingEvidence, Unknown
from ibi.data_engine.sec_edgar.listings import resolve_ticker
from ibi.db.base import get_session_factory, session_scope
from ibi.db.models import TrackedCompanyRecord

MAX_ACTIVE_TRACKED = 50


def _change(session: Session, action: str, query: str, note: str | None) -> str:
    listing = resolve_ticker(session, query)
    if isinstance(listing, Unknown):
        raise ValueError(listing.reason)
    if isinstance(listing, ConflictingEvidence):
        candidates = ", ".join(sorted({entry.entity_id for entry in listing.candidate_values}))
        raise ValueError(f"{listing.reason}. Specify an exact CIK ({candidates}).")

    # Serialize the count-and-write even across CLI installations that use
    # different filesystem locks but share one PostgreSQL database.
    if session.get_bind().dialect.name == "postgresql":
        session.execute(text("LOCK TABLE tracked_companies IN SHARE ROW EXCLUSIVE MODE"))
    row = session.get(TrackedCompanyRecord, listing.cik)
    now = datetime.now(UTC)
    if action == "remove":
        if row is None or not row.active:
            return f"{listing.entity_id} is already untracked"
        row.active = False
        row.updated_at = row.deactivated_at = now
        return f"Deactivated {row.ticker} ({row.entity_id})"

    if row is not None and row.active:
        return f"{row.ticker} ({row.entity_id}) is already active"
    active = session.scalar(
        select(func.count()).select_from(TrackedCompanyRecord).where(TrackedCompanyRecord.active)
    )
    if active >= MAX_ACTIVE_TRACKED:
        raise ValueError(f"Active company limit reached ({MAX_ACTIVE_TRACKED}). Remove one first.")

    if row is None:
        row = TrackedCompanyRecord(cik=listing.cik, added_at=now)
        session.add(row)
    row.entity_id = listing.entity_id
    row.ticker = listing.ticker
    row.name = listing.name
    row.source_document_id = listing.source_document_id
    row.active = True
    row.updated_at = now
    row.deactivated_at = None
    if note is not None:
        row.note = note
    return f"Tracking {row.ticker} ({row.entity_id})"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    add = commands.add_parser("add")
    add.add_argument("identifier", metavar="TICKER|CIK")
    add.add_argument("--note")
    commands.add_parser("remove").add_argument("identifier", metavar="TICKER|CIK")
    commands.add_parser("list").add_argument("--all", action="store_true")
    args = parser.parse_args(argv)

    try:
        if args.action == "list":
            statement = select(TrackedCompanyRecord).order_by(
                TrackedCompanyRecord.ticker, TrackedCompanyRecord.cik
            )
            if not args.all:
                statement = statement.where(TrackedCompanyRecord.active)
            with get_session_factory()() as session:
                for row in session.scalars(statement):
                    state = "active" if row.active else "inactive"
                    note = f" · note {json.dumps(row.note)}" if row.note is not None else ""
                    print(
                        f"{row.ticker} {row.entity_id} {state} · listing {row.source_document_id}"
                        f" · {json.dumps(row.name)}{note}"
                    )
            return 0

        note = getattr(args, "note", None)
        if note is not None and (len(note) > 200 or "\x00" in note):
            raise ValueError("Note must be at most 200 characters and contain no NUL")
        with maintenance(timeout=0), session_scope() as session:
            message = _change(session, args.action, args.identifier, note)
        print(message)
        return 0
    except TimeoutError:
        print("Maintenance lock busy. Retry when the current operation finishes.", file=sys.stderr)
        return 75
    except ValueError as error:
        print(error, file=sys.stderr)
        return 2
    except (OSError, SQLAlchemyError):
        print(
            "Cannot access the maintenance lock or database. Check local settings.", file=sys.stderr
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
