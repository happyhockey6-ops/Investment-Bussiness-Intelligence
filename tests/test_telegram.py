"""Offline transport, clocks, content and receipt tests, with synthetic recipients."""

import io
import json
import re
from contextlib import contextmanager, nullcontext
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import HTTPError, URLError

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ibi.config import Settings
from ibi.db.models import FilingRecord, SourceDocumentRecord, TelegramDelivery, TelegramRun
from ibi.financial_engine import results_store
from ibi.telegram import runner
from ibi.telegram.digest import FOOTER, NO_NEWS, PRICES, digest, parts
from ibi.telegram.schedule import due, serve
from ibi.telegram.sender import Sender, SendError
from tests.integration.test_research_fundamentals import (
    A2,
    ENTITY,
    T2,
)
from tests.integration.test_research_fundamentals import (
    engine as engine,
)
from tests.integration.test_research_fundamentals import (
    seeded as seeded,
)
from tests.integration.test_search_any_ticker import refresh

TOKEN = "123:SENTINEL_PRIVATE"
CHAT = "876543210"


def settings(**kwargs):
    values = dict(telegram_bot_token=TOKEN, telegram_chat_ids=CHAT, telegram_watchlist="aapl, AAPL")
    return Settings(_env_file=None, **(values | kwargs))


@pytest.mark.parametrize(
    "key,value",
    [
        ("telegram_chat_ids", ""),
        ("telegram_chat_ids", "1,2,3"),
        ("telegram_chat_ids", "1,1"),
        ("telegram_chat_ids", "-123"),
        ("telegram_chat_ids", "<CHAT_ID>"),
        ("telegram_bot_token", "<BOT_TOKEN>"),
        ("telegram_timezone", "Etc/Imaginary"),
        ("telegram_send_at", "24:00"),
        ("telegram_send_at", "9:00"),
        ("telegram_watchlist", ""),
        ("telegram_watchlist", ",".join("A" + str(i) for i in range(26))),
        ("telegram_lookback_days", 0),
        ("telegram_lookback_days", 31),
    ],
)
def test_settings_reject_invalid(key, value):
    with pytest.raises(ValidationError) as exc:
        settings(**{key: value})
    assert TOKEN not in str(exc.value) and CHAT not in str(exc.value)


def test_settings_redaction():
    s = settings()
    assert TOKEN not in repr(s) and CHAT not in repr(s)
    assert s.telegram_watchlist == "AAPL"


@pytest.mark.parametrize(
    "code,attempts", [(400, 1), (401, 1), (403, 1), (404, 1), (503, 3), (429, 3), ("network", 3)]
)
def test_transport(code, attempts, caplog, capsys):
    times = []
    now = [0.0]

    def open_request(req, timeout):
        times.append(now[0])
        data = json.loads(req.data)
        assert data["chat_id"] == CHAT and data["link_preview_options"]["is_disabled"]
        if code == "network":
            raise URLError(req.full_url + CHAT)
        raise HTTPError(
            req.full_url, code, CHAT, {}, io.BytesIO(b'{"parameters":{"retry_after":75}}')
        )

    def sleep(n):
        now[0] += n

    sender = Sender(
        settings().telegram_bot_token, open_request=open_request, clock=lambda: now[0], sleep=sleep
    )
    with pytest.raises(SendError) as error:
        sender.send(CHAT, "private report")
    assert len(times) == attempts
    if attempts > 1:
        assert times[1] - times[0] >= 1.1 and times[2] - times[1] >= 2
    if code == 429:
        assert times[1] - times[0] == pytest.approx(60)
    visible = caplog.text + str(error.value) + repr(sender) + capsys.readouterr().out
    assert TOKEN not in visible and CHAT not in visible and error.value.__context__ is None


def test_success_rate_limit_across_recipients():
    times = []
    now = [0.0]

    def post(*args, **kwargs):
        times.append(now[0])
        return io.BytesIO(b'{"ok":true}')

    sender = Sender(
        settings().telegram_bot_token,
        open_request=post,
        clock=lambda: now[0],
        sleep=lambda sec: now.__setitem__(0, now[0] + sec),
    )
    sender.send("1", "a")
    sender.send("2", "b")
    assert times[1] - times[0] >= 1.1


@pytest.mark.parametrize(
    "day,local,utc", [(date(2025, 3, 9), "02:30", 7), (date(2025, 11, 2), "01:00", 5)]
)
def test_dst(day, local, utc):
    assert due(day, settings(telegram_timezone="America/New_York", telegram_send_at=local)) == (
        datetime.combine(day, datetime.min.time(), UTC) + timedelta(hours=utc)
    )


@pytest.mark.parametrize("already", [True, False])
def test_late_start_and_survives_exception(already):
    now = datetime(2026, 1, 1, 12, tzinfo=UTC)
    run = Mock(side_effect=RuntimeError)
    error = Mock()
    wait = Mock(return_value=True)
    serve(settings(), run, lambda day: already, error, clock=lambda: now, wait=wait)
    assert run.call_count == error.call_count == int(not already)
    wait.assert_called_once_with(19.5 * 3600)


def test_lock_timeout(tmp_path):
    with runner.maintenance(tmp_path):
        sender = Mock()
        refresh = Mock()
        assert (
            runner.run_once(
                settings(),
                T2.date(),
                lock=lambda: runner.maintenance(tmp_path, 0),
                factory=Mock(),
                refresh=refresh,
                sender=sender,
            )
            == 1
        )
        sender.send.assert_not_called()
        refresh.assert_not_called()


@pytest.fixture
def evidence(seeded, tmp_path):
    name = "T. Rowe Price & <Fixture>"
    refresh(
        seeded,
        tmp_path,
        {
            "fields": ["cik", "name", "ticker", "exchange"],
            "data": [[320193, name, "AAPL", "Nasdaq"]],
        },
    )
    with Session(seeded) as s, s.begin():
        src = SourceDocumentRecord(
            source="SEC EDGAR", source_tier="primary", retrieval_date=T2, content_sha256="a" * 64
        )
        s.add(src)
        s.flush()
        filing = s.scalar(select(FilingRecord).where(FilingRecord.accession_number == A2))
        filing.source_document_id = src.id
        for suffix, doc_id in [("01", src.id), ("02", None)]:
            s.add(
                FilingRecord(
                    entity_id=ENTITY,
                    source="sec_edgar",
                    accession_number="fixture-" + suffix,
                    form_type="8-K",
                    filing_date=T2.date(),
                    known_available_at=T2,
                    availability_precision="acceptance_timestamp",
                    source_document_id=doc_id,
                )
            )
        for metric in ("ibi:gross_margin", "ibi:free_cash_flow"):
            results_store.build_generation(s, ENTITY, metric, results_store.VersionPair("1", "1"))
    return sessionmaker(bind=seeded)


def test_preview_and_dedup(evidence, capsys, caplog):
    sender = Mock()
    locked = [False]

    @contextmanager
    def lock():
        locked[0] = True
        try:
            yield
        finally:
            locked[0] = False

    def ingest(s, *, tickers, build_metrics):
        assert locked[0] and build_metrics and tickers == ["AAPL", "MSFT"]
        return SimpleNamespace(
            results=[
                SimpleNamespace(status="success", ticker="AAPL"),
                SimpleNamespace(status="failed", ticker="MSFT"),
            ]
        )

    def send(chat, part):
        assert not locked[0]

    sender.send.side_effect = send
    s = settings(telegram_watchlist="AAPL,MSFT")
    kw = dict(factory=evidence, sender=sender, lock=lock, refresh=ingest, clock=lambda: T2)
    day = T2.date()
    assert runner.run_once(s, day, dry=True, **kw) == 1
    sample = capsys.readouterr().out
    facts, unavailable = sample.split("Unavailable or unverified")
    assert "fixture-02" not in facts and "fixture-02" in unavailable
    assert "SEC refresh failed; showing last stored data" in unavailable
    assert "320193/000032019324000123/aapl-20240928.htm" in facts
    assert "fixture01/fixture-01-index.htm" in facts
    assert "108807000000.0000000000 USD" in facts and "calculation" in facts
    assert "ibi:gross_margin" not in facts
    assert "T. Rowe Price &amp; &lt;Fixture&gt;" in facts and PRICES in sample and FOOTER in sample
    # The required verbatim disclaimer contains buy/sell. Remove only exact fixed
    # text and the fixture company/form before checking the generated prose.
    prose = (
        sample.replace(FOOTER, "")
        .replace(PRICES, "")
        .replace("T. Rowe Price &amp; &lt;Fixture&gt;", "")
    )
    assert not re.search(
        r"\b(buy|sell|hold|rank|target price|undervalued|overvalued|score|price)\b", prose, re.I
    )
    sender.send.assert_not_called()
    with evidence() as session:
        assert not session.scalars(select(TelegramRun)).all()
    runner.run_once(s, day, **kw)
    runner.run_once(s, day, **kw)
    assert sender.send.call_count == 1
    runner.run_once(s, day + timedelta(days=1), **kw)
    assert NO_NEWS in sender.send.call_args.args[1]
    runner.run_once(settings(telegram_watchlist="AAPL,MSFT", telegram_chat_ids="222222"), day, **kw)
    assert A2 in sender.send.call_args.args[1]
    assert TOKEN not in sample + caplog.text and CHAT not in sample + caplog.text


def test_partial_failure_and_cap(evidence, monkeypatch):
    with evidence.begin() as s:
        source = s.scalar(
            select(FilingRecord.source_document_id).where(FilingRecord.accession_number == A2)
        )
        for i in range(100):
            s.add(
                FilingRecord(
                    entity_id=ENTITY,
                    source="sec_edgar",
                    accession_number=f"long-{i:03d}",
                    form_type="8-K",
                    filing_date=T2.date(),
                    primary_document="x" * 500,
                    known_available_at=T2,
                    availability_precision="acceptance_timestamp",
                    source_document_id=source,
                )
            )
    s = settings()
    with evidence() as session:
        messages, included = digest(session, s, T2.date(), T2, "x", [])
    assert len(messages) == 10 and all(len(m.encode("utf-16-le")) <= 8192 for m in messages)
    assert 0 < len(included) < 102 and "deferred" in messages[-1]
    assert parts(["x" * 4096, "y"]) == ["x" * 4096, "y"]
    sender = Mock()
    sender.send.side_effect = [None, SendError("http_403")]
    kw = dict(
        factory=evidence,
        refresh=lambda *a, **k: SimpleNamespace(
            results=[SimpleNamespace(status="success", ticker="AAPL")]
        ),
        sender=sender,
        lock=nullcontext,
        clock=lambda: T2,
    )
    assert runner.run_once(s, T2.date(), **kw) == 1
    with evidence() as session:
        assert not session.scalars(select(TelegramDelivery.id)).all()
        failed = session.scalar(select(TelegramRun))
        assert (failed.status, failed.messages_sent, failed.error_category) == (
            "failed",
            1,
            "http_403",
        )
    sender.send.side_effect = None
    assert runner.run_once(s, T2.date(), **kw) == 0
    assert sender.send.call_count == 12
    with evidence() as session:
        assert set(session.scalars(select(TelegramDelivery.accession_number))) == set(included)


def test_two_private_recipients_are_independent(evidence):
    s = settings(telegram_chat_ids="1001,1002")

    def send(chat, message):
        if chat == "1001":
            raise SendError("http_403")

    sender = Mock()
    sender.send.side_effect = send
    kw = dict(
        factory=evidence,
        lock=nullcontext,
        sender=sender,
        clock=lambda: T2,
        refresh=lambda *args, **kwargs: SimpleNamespace(
            results=[SimpleNamespace(status="success", ticker="AAPL")]
        ),
    )
    assert runner.run_once(s, T2.date(), **kw) == 1
    sender.send.side_effect = None
    assert runner.run_once(s, T2.date(), **kw) == 0
    assert [c.args[0] for c in sender.send.call_args_list] == ["1001", "1002", "1001"]
    with evidence() as session:
        statuses = session.scalars(select(TelegramRun.status).order_by(TelegramRun.id)).all()
        assert statuses == ["failed", "sent", "sent", "skipped_duplicate"]


def test_documented_compose_dry_run(evidence, monkeypatch, capsys):
    from ibi.telegram import __main__ as cli

    opts = settings()
    monkeypatch.setattr(cli, "get_settings", lambda: opts)
    monkeypatch.setattr(cli, "configure_logging", lambda **kwargs: None)

    def run(settings, day, *, dry):
        assert dry
        return runner.run_once(
            settings,
            T2.date(),
            dry=dry,
            factory=evidence,
            clock=lambda: T2,
            lock=nullcontext,
            refresh=lambda *a, **k: SimpleNamespace(
                results=[SimpleNamespace(status="success", ticker="AAPL")]
            ),
        )

    monkeypatch.setattr(cli, "run_once", run)
    assert cli.main(["serve", "run-once", "--dry-run"]) == 0
    sample = capsys.readouterr().out
    assert sample.startswith("recipient 1\nConfirmed facts (SEC)") and FOOTER in sample
    print(sample)


def test_metric_requires_a_verified_basis_in_this_digest(evidence):
    with evidence.begin() as session:
        session.scalar(
            select(FilingRecord).where(FilingRecord.accession_number == A2)
        ).source_document_id = None
    with evidence() as session:
        messages, accessions = digest(session, settings(), T2.date(), T2, "x", [])
    assert accessions == ["fixture-01"] and "ibi:free_cash_flow" not in "\n".join(messages)


def test_receipt_constraints(engine):
    from sqlalchemy.exc import IntegrityError

    with Session(engine) as s:
        key = dict(recipient_slot=1, chat_fingerprint="a" * 64, report_local_date=T2.date())
        receipt = dict(**key, accession_number=A2, sent_at=T2)
        success = dict(**key, status="sent", messages_sent=1, started_at=T2, finished_at=T2)
        s.add_all([TelegramDelivery(**receipt), TelegramRun(**success)])
        s.commit()
        for duplicate in (
            TelegramDelivery(**(receipt | {"report_local_date": T2.date() + timedelta(days=1)})),
            TelegramRun(**success),
        ):
            s.add(duplicate)
            with pytest.raises(IntegrityError):
                s.commit()
            s.rollback()
