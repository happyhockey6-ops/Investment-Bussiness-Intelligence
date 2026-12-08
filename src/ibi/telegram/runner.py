"""Run a watchlist refresh, then deliver and record independently for each recipient."""

import fcntl
import hmac
import os
import time
from contextlib import contextmanager
from datetime import UTC, datetime

from sqlalchemy import select, text

from ibi.data_engine.sec_edgar.ingest import run_ingestion
from ibi.db.base import get_session_factory
from ibi.db.models import TelegramDelivery, TelegramRun
from ibi.logging import get_logger, log_context
from ibi.telegram.digest import digest, resolve_watchlist
from ibi.telegram.sender import Sender, SendError

log = get_logger(__name__)


@contextmanager
def maintenance(path="/var/lock/trusty", timeout=1800):
    deadline = time.monotonic() + timeout
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("Maintenance lock busy") from None
                time.sleep(min(1, left))
        yield
    finally:
        os.close(fd)


def recipients(settings):
    if not (
        settings.telegram_bot_token and settings.telegram_chat_ids and settings.telegram_watchlist
    ):
        raise ValueError("Telegram configuration incomplete")
    key = settings.telegram_bot_token.get_secret_value().encode()
    for slot, chat in enumerate(settings.telegram_chat_ids.get_secret_value().split(","), 1):
        yield slot, chat, hmac.digest(key, chat.encode(), "sha256").hex()


def sent(session, day, fingerprint):
    return (
        session.scalar(
            select(TelegramRun.id).where(
                TelegramRun.chat_fingerprint == fingerprint,
                TelegramRun.report_local_date == day,
                TelegramRun.status == "sent",
            )
        )
        is not None
    )


def complete(settings, day):
    with get_session_factory(settings)() as session:
        return all(sent(session, day, fp) for _, _, fp in recipients(settings))


def run_once(
    settings,
    day,
    *,
    dry=False,
    factory=None,
    refresh=run_ingestion,
    lock=maintenance,
    sender=None,
    clock=lambda: datetime.now(UTC),
):
    destinations = list(recipients(settings))
    factory = factory or get_session_factory(settings)
    watchlist = settings.telegram_watchlist.split(",")
    log.info("Waiting for maintenance lock", extra=log_context(operation="telegram.lock"))
    try:
        with lock():
            log.info("Refreshing SEC watchlist", extra=log_context(operation="telegram.refresh"))
            try:
                summary = refresh(settings, tickers=watchlist, build_metrics=True)
                successes = {r.ticker for r in summary.results if r.status == "success"}
                failures = [q for q in watchlist if q not in successes]
            except Exception:
                failures = watchlist
            # Keep the exact directory used by refresh even if another operator
            # publishes a new listing snapshot while recipients are being sent.
            with factory() as session:
                listings = resolve_watchlist(session, settings)
    except TimeoutError:
        log.warning("Maintenance lock busy", extra=log_context(operation="telegram.lock"))
        return 1
    failed = bool(failures)
    for slot, chat, fp in destinations:
        start, count = clock(), 0
        try:
            with factory.begin() as session:
                # Serialize concurrent CLI/scheduler sends through commit, independently
                # of the SEC filesystem lock. Released by rollback on process failure.
                if not dry and session.get_bind().dialect.name == "postgresql":
                    session.execute(text("SELECT pg_advisory_xact_lock(7522940924)"))
                status, category = "skipped_duplicate", None
                log.info(
                    "Select recipient %d", slot, extra=log_context(operation="telegram.select")
                )
                if not sent(session, day, fp):
                    messages, accessions = digest(
                        session, settings, day, start, fp, failures, listings=listings
                    )
                    if dry:
                        print(f"recipient {slot}", *messages, sep="\n")
                        continue
                    log.info(
                        "Send recipient %d", slot, extra=log_context(operation="telegram.send")
                    )
                    # Start the initial pacing interval after acquiring the
                    # cross-process lock, including across concurrent recipients.
                    transport = sender or Sender(settings.telegram_bot_token)
                    try:
                        for message in messages:
                            transport.send(chat, message)
                            count += 1
                    except SendError as exc:
                        status, category, failed = "failed", str(exc), True
                    else:
                        status = "sent"
                        for accession in accessions:
                            session.add(
                                TelegramDelivery(
                                    recipient_slot=slot,
                                    chat_fingerprint=fp,
                                    report_local_date=day,
                                    accession_number=accession,
                                    sent_at=clock(),
                                )
                            )
                if not dry:
                    session.add(
                        TelegramRun(
                            recipient_slot=slot,
                            chat_fingerprint=fp,
                            report_local_date=day,
                            status=status,
                            messages_sent=count,
                            error_category=category,
                            started_at=start,
                            finished_at=clock(),
                        )
                    )
            log.info(
                "Record recipient %d: %s (%s)",
                slot,
                status,
                category or "ok",
                extra=log_context(operation="telegram.record"),
            )
        except Exception:
            failed = True
            if not dry:
                # The send/receipt transaction rolled back. Record only a category,
                # never a URL-bearing exception. A database outage may prevent this.
                try:
                    with factory.begin() as audit:
                        audit.add(
                            TelegramRun(
                                recipient_slot=slot,
                                chat_fingerprint=fp,
                                report_local_date=day,
                                status="failed",
                                messages_sent=count,
                                error_category="processing",
                                started_at=start,
                                finished_at=clock(),
                            )
                        )
                except Exception:
                    log.error(
                        "Cannot record recipient %d failure",
                        slot,
                        extra=log_context(operation="telegram.record"),
                    )
            log.error(
                "Recipient %d processing failed", slot, extra=log_context(operation="telegram")
            )
    return int(failed)
