#!/bin/sh
# Trusty Investments - read-only server preflight.
# Changes nothing: no installs, downloads, writes, restarts or configuration changes.
# Prints only redacted facts: no IP addresses, hostnames, usernames, tokens or firewall rules.
# Any check that cannot be determined prints UNKNOWN; it never assumes a safe answer.
#
# Usage:   sh trusty-preflight.sh /absolute/planned/backup/dir [loopback-port]
# Example: sh trusty-preflight.sh /srv/trusty-backups 8000
# Run as a user in the docker group (sudo is not required; with sudo it is still read-only).

BACKUP_DIR=${1:-}
PORT=${2:-8000}
case "$PORT" in ''|*[!0-9]*) echo "port must be a number"; exit 2;; esac

has() { command -v "$1" >/dev/null 2>&1; }
val() { out=$("$@" 2>/dev/null) && [ -n "$out" ] && printf '%s\n' "$out" || echo UNKNOWN; }
free_mib() {
  out=$(df -Pm "$1" 2>/dev/null | awk 'NR==2 && $4 ~ /^[0-9]+$/ {print $4 " MiB free, " $5 " used"}')
  echo "${out:-UNKNOWN}"
}
svc() {
  has systemctl || { echo UNKNOWN; return; }
  s=$(systemctl is-active "$1" 2>/dev/null)
  case "$s" in active|inactive|failed|activating|deactivating|reloading) echo "$s";; *) echo UNKNOWN;; esac
}
# Reads JSON on stdin and evaluates one Python expression over it as `d`.
# Prints UNKNOWN if python3 is missing, the input is empty or not JSON, or the expression fails.
json_eval() {
  has python3 || { cat >/dev/null; echo UNKNOWN; return; }
  python3 -I -c '
import json, sys
try:
    raw = sys.stdin.read()
    if not raw.strip():
        raise ValueError("empty")
    d = json.loads(raw)
    print(eval("(" + sys.argv[1] + ")", {"__builtins__": {}, "d": d, "isinstance": isinstance, "dict": dict, "list": list, "any": any, "all": all, "str": str, "bool": bool}))
except Exception:
    print("UNKNOWN")
' "$1" 2>/dev/null || echo UNKNOWN
}

echo "== system"
os=$(grep -m1 '^PRETTY_NAME=' /etc/os-release 2>/dev/null | cut -d= -f2- | tr -d '"')
echo "os: ${os:-UNKNOWN}"
echo "kernel: $(val uname -r)"
if [ -e /var/run/reboot-required ]; then echo "reboot pending: yes"; else echo "reboot pending: no"; fi
echo "cpus: $(val nproc)"
load=$(cut -d' ' -f1-3 /proc/loadavg 2>/dev/null)
echo "load avg (1/5/15 min): ${load:-UNKNOWN}"
mem=$(free -m 2>/dev/null | awk '/^Mem:/ {print "memory MiB: total " $2 ", available " $7}
                                  /^Swap:/ {print "swap MiB: total " $2 ", used " $3}')
echo "${mem:-memory: UNKNOWN}"
if has timedatectl; then
  echo "clock synchronized: $(val timedatectl show -p NTPSynchronized --value)"
else
  echo "clock synchronized: UNKNOWN"
fi

echo "== docker"
ROOT=""
if ! has docker; then
  echo "docker: not installed"
elif ! docker info >/dev/null 2>&1; then
  echo "docker: installed, but daemon not reachable by this user (not running, or user not in docker group)"
else
  echo "engine: $(val docker version --format '{{.Server.Version}}')"
  if docker compose version >/dev/null 2>&1; then
    echo "compose: $(val docker compose version --short)"
    if projects=$(docker compose ls -a --format json 2>/dev/null); then
      found=$(printf '%s' "$projects" | json_eval \
        '("yes" if any(isinstance(p, dict) and p.get("Name") == "trusty" for p in d) else "no") if isinstance(d, list) else "UNKNOWN"')
    else
      found=UNKNOWN
    fi
    echo "existing compose project 'trusty': $found"
  else
    echo "compose: not installed (Compose v2 plugin required)"
    echo "existing compose project 'trusty': UNKNOWN"
  fi
  echo "cgroup: $(val docker info --format 'v{{.CgroupVersion}} memory-limit={{.MemoryLimit}} pids-limit={{.PidsLimit}}')"
  ROOT=$(docker info --format '{{.DockerRootDir}}' 2>/dev/null) || ROOT=""
  if [ -n "$ROOT" ]; then echo "docker data disk: $(free_mib "$ROOT")"; else echo "docker data disk: UNKNOWN"; fi
  if ids=$(docker ps -q 2>/dev/null); then
    echo "running containers (count): $(printf '%s' "$ids" | grep -c .)"
  else
    echo "running containers (count): UNKNOWN"
  fi
  if vols=$(docker volume ls -q 2>/dev/null); then
    echo "existing volumes named trusty_* (count): $(printf '%s\n' "$vols" | grep -c '^trusty_')"
  else
    echo "existing volumes named trusty_* (count): UNKNOWN"
  fi
fi

echo "== storage"
echo "root disk: $(free_mib /)"
inodes=$(df -Pi / 2>/dev/null | awk 'NR==2 && $4 ~ /^[0-9]+$/ {print $4}')
echo "root inodes free: ${inodes:-UNKNOWN}"
if [ -z "$BACKUP_DIR" ]; then
  echo "backup dir: not given (pass the planned absolute path as the first argument)"
elif [ -d "$BACKUP_DIR" ]; then
  echo "backup dir exists: yes; $(free_mib "$BACKUP_DIR")"
  a=$(stat -c %d "$BACKUP_DIR" 2>/dev/null)
  b=""
  [ -n "$ROOT" ] && b=$(stat -c %d "$ROOT" 2>/dev/null)
  if [ -z "$a" ] || [ -z "$b" ]; then same=UNKNOWN
  elif [ "$a" = "$b" ]; then same=yes
  else same=no
  fi
  echo "backup dir on same filesystem as docker data: $same"
  mode=$(stat -c '%a %u' "$BACKUP_DIR" 2>/dev/null)
  echo "backup dir mode and owner uid: ${mode:-UNKNOWN}"
elif [ -e "$BACKUP_DIR" ]; then
  echo "backup dir exists: path exists but is not a directory"
else
  echo "backup dir exists: no (it will be created only during the approved install)"
fi

echo "== exposure (yes/no and counts only)"
if has ss && listening=$(ss -Hltn 2>/dev/null); then
  if printf '%s\n' "$listening" | awk -v p=":$PORT" '$4 != "" && substr($4, length($4) - length(p) + 1) == p {f=1} END {exit !f}'; then
    echo "loopback port $PORT free: no"
  else
    echo "loopback port $PORT free: yes"
  fi
  if printf '%s\n' "$listening" | awk '$4 ~ /:5432$/ {f=1} END {exit !f}'; then
    echo "anything listening on 5432: yes"
  else
    echo "anything listening on 5432: no"
  fi
  echo "listening TCP sockets (count): $(printf '%s' "$listening" | grep -c .)"
else
  echo "loopback port $PORT free: UNKNOWN"
  echo "anything listening on 5432: UNKNOWN"
  echo "listening TCP sockets (count): UNKNOWN"
fi
echo "ufw service: $(svc ufw)"
proxies=""
proxy_unknown=0
for s in nginx caddy apache2 traefik haproxy; do
  state=$(svc "$s")
  [ "$state" = active ] && proxies="$proxies $s"
  [ "$state" = UNKNOWN ] && proxy_unknown=1
done
if [ -n "$proxies" ]; then
  echo "reverse proxy services running:$proxies"
elif [ "$proxy_unknown" = 1 ]; then
  echo "reverse proxy services running: UNKNOWN"
else
  echo "reverse proxy services running: none"
fi

echo "== tailscale"
if ! has tailscale; then
  echo "tailscale: not installed"
  echo "funnel: UNKNOWN (tailscale not installed)"
else
  echo "version: $(tailscale version 2>/dev/null | head -n1 | grep . || echo UNKNOWN)"
  if status=$(tailscale status --json 2>/dev/null); then
    state=$(printf '%s' "$status" | json_eval \
      '("yes" if d.get("BackendState") == "Running" else "no") if isinstance(d, dict) and isinstance(d.get("BackendState"), str) else "UNKNOWN"')
  else
    state=UNKNOWN
  fi
  echo "connected to tailnet: $state"
  # AllowFunnel maps host:port to a boolean; Funnel is on only if a value is true.
  if serve=$(tailscale serve status --json 2>/dev/null); then
    funnel=$(printf '%s' "$serve" | json_eval '
"UNKNOWN" if not isinstance(d, dict) else
"no" if d.get("AllowFunnel") is None else
"UNKNOWN" if not isinstance(d.get("AllowFunnel"), dict) else
"UNKNOWN" if not all(isinstance(v, bool) for v in d["AllowFunnel"].values()) else
("YES" if any(d["AllowFunnel"].values()) else "no")')
    configured=$(printf '%s' "$serve" | json_eval \
      '("yes" if bool(d.get("TCP")) or bool(d.get("Web")) else "no") if isinstance(d, dict) else "UNKNOWN"')
  else
    funnel=UNKNOWN
    configured=UNKNOWN
  fi
  case "$funnel" in
    YES) echo "funnel: ENABLED - stop and report this";;
    no) echo "funnel: not enabled";;
    *) echo "funnel: UNKNOWN";;
  esac
  echo "existing serve configuration: $configured"
fi

echo "== monitoring prerequisites"
echo "python3: $(val python3 --version)"
echo "== done (nothing was changed)"
