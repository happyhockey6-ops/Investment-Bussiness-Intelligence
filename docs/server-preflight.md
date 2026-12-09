# Shared Singapore host preflight

Run these inspection commands locally on the host before installation. Record
results privately. Use an administrator for firewall and Docker inspection.
If a check fails or ownership of a service is unclear, stop and coordinate
with its owner. This checklist does not install anything.

For a quick, redacted summary run `sh scripts/trusty-preflight.sh /absolute/planned/backup/dir`.
It prints only yes/no, counts and versions (no addresses, hostnames, usernames or rules), reports
`UNKNOWN` whenever a check cannot be determined, and changes nothing. Treat any `UNKNOWN` or
`funnel: ENABLED` as a stop until reviewed. The detailed table below remains the reference.

| Check | Read-only commands | Pass criteria |
|---|---|---|
| OS and kernel | `cat /etc/os-release`, `uname -rmo`, `test ! -e /var/run/reboot-required` | Supported, patched Ubuntu 24.04 LTS kernel, no pending reboot during the install window. |
| Compute | `nproc`, `uptime`, `free -h`, `swapon --show`, `vmstat 1 5` | Recheck at peak load. Two CPUs, capacity for 1,280 MiB steady and 2,048 MiB with one tool, plus the OS and other workloads. No sustained swapping. The observed 2.8 GB available is a snapshot. |
| Storage | `docker info --format '{{.DockerRootDir}}'`, `df -hT`, `df -i` | Both Docker data and backup filesystems have room for growth, the configured reserve, retained sets, staged restore and prior database. Inodes available. |
| Runtime | `docker version`, `docker compose version`, `docker info`, `python3 --version` | Server Engine 28+, Compose v2, cgroup CPU, memory and PID limits supported, Python 3.11+ for monitoring. |
| Ports and routes | `sudo ss -lntup`, `docker ps --format '{{.Names}} {{.Ports}}'` | Chosen loopback port free. Existing proxies have no public route to it. PostgreSQL needs no host port. |
| Firewall | `sudo ufw status verbose`, `sudo nft list ruleset`, `sudo iptables -t nat -S` | Inspect Docker NAT and IPv6 as well as UFW. No public forwarding to the app or database. Leave unrelated rules alone. |
| Existing owners | `docker compose ls -a`, `docker volume ls`, `docker network ls`, `systemctl list-units --type=service --state=running` | Project trusty and its resources are unused or belong to the confirmed existing Trusty installation. Other services retain their resources. |
| Tailnet | `tailscale status`, `tailscale serve status`, `tailscale funnel status` | Approved server identity, exclusive tag, HTTPS endpoint available, no Funnel. Check grants and device approvals in the admin console. |
| Backup | `findmnt -T /absolute/backup/path`, `stat /absolute/backup/path`, `df -h /absolute/backup/path` | Private directory outside checkout writable by recovery UID 10001. Confirm private off-site pull route, destination capacity and monthly rehearsal owner before ingestion. |
| Clock | `timedatectl status` | Synchronized system clock; UTC timestamp order and backup age are meaningful. |

For an upgrade from a directory-derived Compose project name, inspect existing
volume labels first. Keep using the original project via `-p ORIGINAL` or
`COMPOSE_PROJECT_NAME` on **every** command (including monitoring). A fresh
project name selects different volumes. Never initialize over uncertain data.
