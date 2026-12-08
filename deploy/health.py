"""Read-only host checks. Keep Compose configuration and command stderr private."""

import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

from deploy.recovery import backup_sets, positive, verify_set


def output(*args):
    return subprocess.check_output(args, stderr=subprocess.DEVNULL, text=True, timeout=30).strip()


def healthy(service):
    container = output("docker", "compose", "ps", "-q", service)
    return output("docker", "inspect", "-f", "{{.State.Health.Status}}", container) == "healthy"


def query(sql):
    return output(
        "docker",
        "compose",
        "exec",
        "-T",
        "db",
        "psql",
        "-XAt",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        "ibi",
        "-d",
        "ibi",
        "-c",
        sql,
    )


def main():
    failures = []

    def check(label, inspect):
        try:
            passed = inspect()
        except (OSError, ValueError, KeyError, TypeError, IndexError, subprocess.SubprocessError):
            passed = False
        print(f"{'OK' if passed else 'FAIL'} {label}")
        if not passed:
            failures.append(label)

    try:
        services = json.loads(
            output(
                "docker",
                "compose",
                "--profile",
                "tools",
                "--profile",
                "telegram",
                "config",
                "--format",
                "json",
            )
        )["services"]
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        services = {}

    def endpoint():
        port = services["app"]["ports"][0]
        if port["host_ip"] != "127.0.0.1":
            return False
        url = f"http://127.0.0.1:{int(port['published'])}/healthz"
        return json.loads(output("curl", "--noproxy", "*", "-fsS", "--max-time", "5", url)) == {
            "status": "ok"
        }

    def directory():
        paths = [v["source"] for v in services["backup"]["volumes"] if v["target"] == "/backups"]
        return Path(paths[0])

    def setting(key):
        return positive(services["backup"]["environment"][key])

    def recent():
        newest = backup_sets(directory())[0]
        verify_set(newest)
        stamp = datetime.strptime(newest.name, "%Y%m%dT%H%M%S%fZ").replace(tzinfo=UTC)
        hours = setting("TRUSTY_BACKUP_MAX_AGE_HOURS")
        return timedelta(0) <= datetime.now(UTC) - stamp <= timedelta(hours=hours)

    for service in ("app", "db"):
        check(f"{service} container healthy", lambda service=service: healthy(service))
    check("loopback /healthz", endpoint)
    check("database SELECT 1", lambda: query("SELECT 1") == "1")
    check(
        "backup eligibility (missing source SHA-256 blocks backup)",
        lambda: (
            query(
                "SELECT NOT EXISTS (SELECT FROM source_documents "
                "WHERE content_sha256 IS NULL OR content_sha256 = '')"
            )
            == "t"
        ),
    )
    check("newest backup verified and within age limit", recent)
    check(
        "backup filesystem free space",
        lambda: shutil.disk_usage(directory()).free >= setting("TRUSTY_BACKUP_MIN_MIB") * 1024**2,
    )

    def database_disk():
        report = output(
            "docker", "compose", "exec", "-T", "db", "df", "-Pk", "/var/lib/postgresql/data"
        )
        available_kib = int(report.splitlines()[-1].split()[-3])
        return available_kib >= setting("TRUSTY_BACKUP_MIN_MIB") * 1024

    check("database filesystem free space", database_disk)
    if services.get("telegram", {}).get("environment", {}).get("IBI_TELEGRAM_BOT_TOKEN"):
        check(
            "Telegram sent for each recipient on latest due local date",
            lambda: (
                output(
                    "docker",
                    "compose",
                    "exec",
                    "-T",
                    "telegram",
                    "python",
                    "-m",
                    "ibi.telegram",
                    "check",
                )
                == ""
            ),
        )
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
