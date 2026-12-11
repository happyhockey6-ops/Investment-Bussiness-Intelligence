"""Offline transport, clocks, content and receipt tests, with synthetic recipients."""

import io
import json
from datetime import UTC, date, datetime, timedelta
from unittest.mock import Mock
from urllib.error import HTTPError, URLError

import pytest
from pydantic import ValidationError
from sqlalchemy.orm import Session

from ibi.config import Settings
from ibi.db.models import TelegramDelivery, TelegramRun
from ibi.telegram.schedule import due, serve
from ibi.telegram.sender import Sender, SendError
from tests.integration.test_research_fundamentals import (
    A2,
    T2,
)
from tests.integration.test_research_fundamentals import (
    engine as engine,
)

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
