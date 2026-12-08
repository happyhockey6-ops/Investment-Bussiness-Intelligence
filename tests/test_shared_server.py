"""Offline shared host contracts and operator guardrails."""

import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from deploy import health, recovery

ROOT = Path(__file__).resolve().parents[1]


def test_shared_host_contract():
    cfg = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    assert cfg["name"] == "trusty"
    for name, service in cfg["services"].items():
        group = name.upper() if name in {"db", "app"} else "TOOL"
        memory = "512m" if name == "app" else "768m"
        mem_group = "TELEGRAM" if name == "telegram" else group
        assert service["mem_limit"] == "${TRUSTY_" + mem_group + "_MEMORY:-" + memory + "}"
        assert service["cpus"] == "${TRUSTY_" + group + "_CPUS:-1.0}"
        assert service["pids_limit"] == "${TRUSTY_PIDS_LIMIT:-128}"
        assert service["logging"] == {
            "driver": "json-file",
            "options": {"max-size": "10m", "max-file": "3"},
        }
        assert service["networks"] == ["private"] and "network_mode" not in service
        assert service["cap_drop"] == ["ALL"] and "cap_add" not in service
        assert service["security_opt"] == ["no-new-privileges:true"]
    db = cfg["services"]["db"]
    assert db["user"] == "postgres"
    for setting in (
        "shared_buffers=192MB",
        "effective_cache_size=512MB",
        "work_mem=8MB",
        "maintenance_work_mem=64MB",
        "max_connections=30",
    ):
        assert "-c " + setting in db["entrypoint"][-1]


def make_set(root, stamp):
    directory = root / stamp.strftime("%Y%m%dT%H%M%S%fZ")
    directory.mkdir()
    for name in recovery.FILES:
        (directory / name).write_bytes(b"fixture")
    (directory / "manifest.json").write_text(
        json.dumps(
            {
                "code_commit": "a" * 40,
                "alembic_revision": "head",
                "sha256": {n: recovery.digest(directory / n) for n in recovery.FILES},
            }
        )
    )
    return directory


def test_retention(tmp_path, monkeypatch):
    monkeypatch.setattr(recovery, "BACKUPS", tmp_path)
    now = datetime.now(UTC)
    new, corrupt, previous, old = [make_set(tmp_path, now - timedelta(days=i)) for i in range(4)]
    (corrupt / "extra").touch()
    (tmp_path / ".partial-staging").mkdir()
    (tmp_path / "20200101T000000000000Z").symlink_to(old, target_is_directory=True)
    (new / "database.dump").write_bytes(b"incomplete")
    with pytest.raises(ValueError, match="SHA-256"):
        recovery.apply_retention(new, 2)
    assert old.exists()
    (new / "database.dump").write_bytes(b"fixture")
    recovery.apply_retention(new, 2)
    assert previous.exists() and new.exists() and corrupt.exists() and not old.exists()
    assert (tmp_path / ".partial-staging").exists()
    assert (tmp_path / "20200101T000000000000Z").is_symlink()


def test_low_disk_stops_before_database_or_retention(tmp_path, monkeypatch):
    monkeypatch.setattr(recovery, "BACKUPS", tmp_path)
    monkeypatch.setenv("TRUSTY_BACKUP_MIN_MIB", "999999999999")
    prior = make_set(tmp_path, datetime.now(UTC))
    with pytest.raises(ValueError, match="Insufficient"):
        recovery.backup()
    assert list(tmp_path.iterdir()) == [prior]


@pytest.mark.parametrize(
    "failure",
    [
        "none",
        "app",
        "db",
        "http",
        "sql",
        "hash",
        "old",
        "disk",
        "corrupt",
        "config",
        "dbdisk",
        "telegram",
    ],
)
def test_monitor_commands(tmp_path, monkeypatch, capsys, failure):
    folder = make_set(tmp_path, datetime.now(UTC) - timedelta(hours=40 if failure == "old" else 1))
    if failure == "corrupt":
        (folder / "database.dump").unlink()

    def stub(*args):
        if "config" in args:
            if failure == "config":
                raise subprocess.CalledProcessError(1, args)
            return json.dumps(
                {
                    "services": {
                        "telegram": {
                            "environment": {
                                "IBI_TELEGRAM_BOT_TOKEN": "configured"
                                if failure == "telegram"
                                else ""
                            }
                        },
                        "backup": {
                            "environment": {
                                "TRUSTY_BACKUP_MIN_MIB": "1",
                                "TRUSTY_BACKUP_MAX_AGE_HOURS": "36",
                            },
                            "volumes": [{"source": str(tmp_path), "target": "/backups"}],
                        },
                        "app": {"ports": [{"host_ip": "127.0.0.1", "published": "8001"}]},
                    }
                }
            )
        if args[-1] == "check":
            assert failure == "telegram" and "ibi.telegram" in args
            raise subprocess.CalledProcessError(1, args)
        if "df" in args:
            free = 0 if failure == "dbdisk" else 20000
            return f"/dev/test 25000 5000 {free} 20% /data"
        if "ps" in args:
            return args[-1]
        if "inspect" in args:
            return "unhealthy" if args[-1] == failure else "healthy"
        if args[0] == "curl":
            assert args[-1] == "http://127.0.0.1:8001/healthz"
            return "{}" if failure == "http" else '{"status":"ok"}'
        if args[-1] == "SELECT 1":
            return "" if failure == "sql" else "1"
        assert "content_sha256 IS NULL" in args[-1]
        return "f" if failure == "hash" else "t"

    monkeypatch.setattr(health, "output", stub)
    usage = shutil.disk_usage(tmp_path)._replace(free=0 if failure == "disk" else 2**30)
    monkeypatch.setattr(health.shutil, "disk_usage", lambda p: usage)
    assert health.main() == int(failure != "none")
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 8 + int(failure == "telegram")
    assert sum(line.startswith("FAIL") for line in lines) == (
        4 if failure == "config" else int(failure != "none")
    )
    if failure == "hash":
        assert "FAIL backup eligibility (missing source SHA-256 blocks backup)" in lines
