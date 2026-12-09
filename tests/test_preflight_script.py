"""Offline tests for scripts/trusty-preflight.sh with stubbed host commands.

Every external tool the script may call (docker, ss, systemctl, tailscale,
timedatectl, python3) is replaced by a stub or removed from PATH. Nothing
touches the real Docker daemon, network or Tailscale.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "trusty-preflight.sh"
SHELL = shutil.which("dash") or "/bin/sh"
CORE = ("grep", "awk", "cut", "tr", "df", "stat", "uname", "nproc", "free", "head", "cat")
SENSITIVE = ("SECRET-HOST", "203.0.113.7", "127.0.0.1", "0.0.0.0", "ts.net", "operator-user")

DOCKER_OK = """case "$*" in
"info") exit 0;;
"version --format"*) echo 28.1.1;;
"compose version") exit 0;;
"compose version --short") echo 2.35.1;;
"compose ls -a --format json") echo '[{"Name":"other","ConfigFiles":"/home/operator-user/x"}]';;
"info --format v"*) echo "v2 memory-limit=true pids-limit=true";;
"info --format {{.DockerRootDir}}") echo /;;
"ps -q") printf 'a1\\nb2\\n';;
"volume ls -q") printf 'other_data\\n';;
*) exit 1;;
esac"""
SS_OK = """printf 'LISTEN 0 4096 127.0.0.53%%lo:53 0.0.0.0:*\\n'
printf 'LISTEN 0 128 203.0.113.7:22 0.0.0.0:*\\n'
printf 'LISTEN 0 511 [::]:18000 [::]:*\\n'"""
SYSTEMCTL_OK = 'case "$2" in ufw) echo active;; *) echo inactive; exit 3;; esac'


def tailscale(serve, status='{"BackendState":"Running","Self":{"HostName":"SECRET-HOST"}}'):
    return f"""case "$*" in
version) echo 1.80.0;;
"status --json") echo '{status}';;
"serve status --json") echo '{serve}';;
*) exit 1;;
esac"""


TS_OK = tailscale('{"TCP":{"443":{"HTTPS":true}},"AllowFunnel":{"SECRET-HOST.ts.net:443":false}}')
HEALTHY = {
    "docker": DOCKER_OK,
    "ss": SS_OK,
    "systemctl": SYSTEMCTL_OK,
    "tailscale": TS_OK,
    "timedatectl": "echo yes",
    "python3": None,
}
FAIL = 'echo "error on SECRET-HOST 203.0.113.7" >&2; exit 1'


def run(tmp_path, tools, *args):
    """Run the script with only CORE utilities plus the given stubs on PATH.

    tools maps a command name to a stub body, to None (the real interpreter, for
    python3), or is omitted to make the command unavailable.
    """
    bin_dir = Path(tempfile.mkdtemp(prefix="bin", dir=tmp_path))
    for name in CORE:
        (bin_dir / name).symlink_to(shutil.which(name))
    for name, body in tools.items():
        if body is None:
            (bin_dir / name).symlink_to(sys.executable)
        else:
            (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n")
            (bin_dir / name).chmod(0o755)
    backup = tmp_path / "backups"
    backup.mkdir(exist_ok=True)
    before = sorted(p.name for p in tmp_path.rglob("*"))
    result = subprocess.run(
        [SHELL, str(SCRIPT), *(args or (str(backup),))],
        env={"PATH": str(bin_dir), "LC_ALL": "C"},
        capture_output=True,
        text=True,
        timeout=60,
        cwd=tmp_path,
    )
    assert sorted(p.name for p in tmp_path.rglob("*")) == before, "script wrote files"
    out = result.stdout + result.stderr
    for marker in SENSITIVE:
        assert marker not in out, marker
    return result.returncode, dict(
        line.split(": ", 1) for line in result.stdout.splitlines() if ": " in line
    )


def test_healthy(tmp_path):
    code, out = run(tmp_path, HEALTHY)
    assert code == 0
    assert out["engine"] == "28.1.1" and out["compose"] == "2.35.1"
    assert out["existing compose project 'trusty'"] == "no"
    assert out["running containers (count)"] == "2"
    assert out["existing volumes named trusty_* (count)"] == "0"
    assert out["backup dir on same filesystem as docker data"] in {"yes", "no"}
    assert out["loopback port 8000 free"] == "yes"
    assert out["anything listening on 5432"] == "no"
    assert out["listening TCP sockets (count)"] == "3"
    assert out["ufw service"] == "active"
    assert out["reverse proxy services running"] == "none"
    assert out["connected to tailnet"] == "yes"
    assert out["funnel"] == "not enabled"
    assert out["existing serve configuration"] == "yes"
    assert out["clock synchronized"] == "yes"


def test_existing_trusty_project_and_volumes(tmp_path):
    docker = DOCKER_OK.replace('"Name":"other"', '"Name":"trusty"').replace(
        "other_data", "trusty_pgdata\\ntrusty_snapshots"
    )
    _, out = run(tmp_path, {**HEALTHY, "docker": docker})
    assert out["existing compose project 'trusty'"] == "yes"
    assert out["existing volumes named trusty_* (count)"] == "2"


@pytest.mark.parametrize(
    "serve,expected",
    [
        ('{"Web":{"x:443":{}},"AllowFunnel":{"x:443":true}}', "ENABLED - stop and report this"),
        ('{"AllowFunnel":{"a:443":false,"b:8443":true}}', "ENABLED - stop and report this"),
        ('{"AllowFunnel":{"x:443":false}}', "not enabled"),
        ("{}", "not enabled"),
        ('{"AllowFunnel":{"x:443":"on"}}', "UNKNOWN"),
        ('{"AllowFunnel":true}', "UNKNOWN"),
        ("[]", "UNKNOWN"),
        ("No serve config", "UNKNOWN"),
        ("", "UNKNOWN"),
    ],
)
def test_funnel_reads_actual_booleans(tmp_path, serve, expected):
    _, out = run(tmp_path, {**HEALTHY, "tailscale": tailscale(serve)})
    assert out["funnel"] == expected


def test_tailscale_failures_are_unknown(tmp_path):
    ts = 'case "$1" in version) echo 1.80.0;; *) ' + FAIL + ";; esac"
    _, out = run(tmp_path, {**HEALTHY, "tailscale": ts})
    assert out["connected to tailnet"] == "UNKNOWN"
    assert out["funnel"] == "UNKNOWN"
    assert out["existing serve configuration"] == "UNKNOWN"


def test_tailscale_missing(tmp_path):
    tools = dict(HEALTHY)
    del tools["tailscale"]
    _, out = run(tmp_path, tools)
    assert out["tailscale"] == "not installed"
    assert out["funnel"] == "UNKNOWN (tailscale not installed)"


def test_without_python_json_checks_are_unknown(tmp_path):
    tools = dict(HEALTHY)
    del tools["python3"]
    _, out = run(tmp_path, tools)
    assert out["existing compose project 'trusty'"] == "UNKNOWN"
    assert out["connected to tailnet"] == "UNKNOWN"
    assert out["funnel"] == "UNKNOWN"
    assert out["python3"] == "UNKNOWN"


@pytest.mark.parametrize("ss", [FAIL, None])
def test_port_checks_unknown_when_ss_fails_or_missing(tmp_path, ss):
    tools = dict(HEALTHY)
    if ss is None:
        del tools["ss"]
    else:
        tools["ss"] = ss
    _, out = run(tmp_path, tools)
    assert out["loopback port 8000 free"] == "UNKNOWN"
    assert out["anything listening on 5432"] == "UNKNOWN"
    assert out["listening TCP sockets (count)"] == "UNKNOWN"


def test_ports_in_use(tmp_path):
    ss = "printf 'LISTEN 0 4096 127.0.0.1:8000 0.0.0.0:*\\nLISTEN 0 244 [::1]:5432 [::]:*\\n'"
    _, out = run(tmp_path, {**HEALTHY, "ss": ss})
    assert out["loopback port 8000 free"] == "no"
    assert out["anything listening on 5432"] == "yes"


def test_similar_port_is_not_a_match(tmp_path):
    _, out = run(tmp_path, HEALTHY, str(tmp_path / "backups"), "8000")
    assert out["loopback port 8000 free"] == "yes"  # :18000 must not match


def test_docker_command_failures_are_unknown(tmp_path):
    docker = (
        """case "$*" in
"info") exit 0;;
"compose version") exit 0;;
"compose version --short") echo 2.35.1;;
*) """
        + FAIL
        + ";; esac"
    )
    _, out = run(tmp_path, {**HEALTHY, "docker": docker})
    assert out["existing compose project 'trusty'"] == "UNKNOWN"
    assert out["docker data disk"] == "UNKNOWN"
    assert out["running containers (count)"] == "UNKNOWN"
    assert out["existing volumes named trusty_* (count)"] == "UNKNOWN"
    assert out["backup dir on same filesystem as docker data"] == "UNKNOWN"


def test_compose_non_list_json_is_unknown(tmp_path):
    docker = DOCKER_OK.replace(
        """'[{"Name":"other","ConfigFiles":"/home/operator-user/x"}]'""", """'{"Name":"trusty"}'"""
    )
    _, out = run(tmp_path, {**HEALTHY, "docker": docker})
    assert out["existing compose project 'trusty'"] == "UNKNOWN"


def test_compose_plugin_missing(tmp_path):
    docker = DOCKER_OK.replace('"compose version") exit 0;;', '"compose version") exit 1;;')
    _, out = run(tmp_path, {**HEALTHY, "docker": docker})
    assert out["compose"] == "not installed (Compose v2 plugin required)"
    assert out["existing compose project 'trusty'"] == "UNKNOWN"


def test_unstatable_docker_root_is_unknown(tmp_path):
    docker = DOCKER_OK.replace(
        'DockerRootDir}}") echo /;;', 'DockerRootDir}}") echo /nonexistent/x;;'
    )
    _, out = run(tmp_path, {**HEALTHY, "docker": docker})
    assert out["backup dir on same filesystem as docker data"] == "UNKNOWN"


@pytest.mark.parametrize("docker", ["exit 1", None])
def test_docker_unreachable_or_missing(tmp_path, docker):
    tools = dict(HEALTHY)
    if docker is None:
        del tools["docker"]
    else:
        tools["docker"] = docker
    _, out = run(tmp_path, tools)
    assert out["docker"].startswith("not installed" if docker is None else "installed, but daemon")
    assert out["backup dir on same filesystem as docker data"] == "UNKNOWN"


@pytest.mark.parametrize(
    "systemctl", ['echo "System has not been booted with systemd" >&2; exit 1', None]
)
def test_service_state_unknown_without_systemd(tmp_path, systemctl):
    tools = dict(HEALTHY)
    if systemctl is None:
        del tools["systemctl"]
    else:
        tools["systemctl"] = systemctl
    _, out = run(tmp_path, tools)
    assert out["ufw service"] == "UNKNOWN"
    assert out["reverse proxy services running"] == "UNKNOWN"


def test_backup_dir_states(tmp_path):
    _, out = run(tmp_path, HEALTHY, str(tmp_path / "missing"))
    assert out["backup dir exists"].startswith("no")
    _, out = run(tmp_path, HEALTHY, "")
    assert out["backup dir"].startswith("not given")


def test_rejects_non_numeric_port(tmp_path):
    code, _ = run(tmp_path, HEALTHY, str(tmp_path), "8000;id")
    assert code == 2


def test_script_has_no_state_changing_commands():
    text = SCRIPT.read_text()
    code = "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith(("#", "echo"))
    )
    for word in (
        " rm ",
        "mkdir",
        "touch",
        "chmod",
        "chown",
        " mv ",
        " cp ",
        "tee ",
        "curl",
        "wget",
        "apt",
        "install",
        "systemctl restart",
        "systemctl start",
        "systemctl stop",
        "ufw allow",
        "tailscale up",
        "tailscale serve --",
        "tailscale funnel",
        "docker run",
        "docker compose up",
        "sudo",
    ):
        assert word not in code, word
    # Redirections only to /dev/null.
    for line in code.splitlines():
        stripped = line.replace("2>/dev/null", "").replace(">/dev/null", "").replace("2>&1", "")
        assert ">" not in stripped.replace("->", "").replace(">=", ""), line


def test_runs_under_posix_shell_syntax_check():
    assert subprocess.run([SHELL, "-n", str(SCRIPT)]).returncode == 0
    assert os.access(SCRIPT, os.X_OK)
