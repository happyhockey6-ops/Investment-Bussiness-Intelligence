import argparse
import signal
import sys
from datetime import UTC, datetime, timedelta
from threading import Event

from ibi.config import get_settings
from ibi.logging import configure_logging
from ibi.telegram.runner import complete, log, recipients, run_once
from ibi.telegram.schedule import due, local_day, serve


def stop(signum, frame):
    raise SystemExit(0)


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    # Compose appends one-off command arguments to its required serve entrypoint.
    if args[:2] == ["serve", "run-once"]:
        args.pop(0)
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve")
    commands.add_parser("check")
    commands.add_parser("run-once").add_argument("--dry-run", action="store_true")
    options = parser.parse_args(args)
    try:
        settings = get_settings()
        list(recipients(settings))
        configure_logging(level=settings.log_level, fmt=settings.log_format)
        now = datetime.now(UTC)
        today = local_day(now, settings)
        if options.command == "check":
            latest = today if now >= due(today, settings) else today - timedelta(days=1)
            return int(not complete(settings, latest))
        if options.command == "run-once":
            return run_once(settings, today, dry=options.dry_run)
        signal.signal(signal.SIGTERM, stop)
        serve(
            settings,
            lambda day: run_once(settings, day),
            lambda day: complete(settings, day),
            lambda: log.error("Daily report failed"),
            wait=Event().wait,
        )
        return 0
    except Exception:
        log.error("Telegram configuration or run failed")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
