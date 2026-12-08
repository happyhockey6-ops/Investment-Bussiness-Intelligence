"""Resolve a local wall time on the UTC timeline, including timezone transitions."""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo


def due(day, settings):
    zone = ZoneInfo(settings.telegram_timezone)
    wall = datetime.combine(day, time.fromisoformat(settings.telegram_send_at))
    while True:
        first = wall.replace(tzinfo=zone, fold=0).astimezone(UTC)
        if first.astimezone(zone).replace(tzinfo=None) == wall:
            return first
        wall += timedelta(minutes=1)


def local_day(now, settings):
    return now.astimezone(ZoneInfo(settings.telegram_timezone)).date()


def serve(settings, run, complete, log_failure, *, clock=lambda: datetime.now(UTC), wait):
    attempted = None
    while True:
        now = clock()
        today = local_day(now, settings)
        target = due(today, settings)
        if now >= target:
            if attempted != today:
                attempted = today
                try:
                    if not complete(today):
                        run(today)
                except Exception:
                    log_failure()
            target = due(today + timedelta(days=1), settings)
        if wait(max(0, (target - clock()).total_seconds())):
            return
