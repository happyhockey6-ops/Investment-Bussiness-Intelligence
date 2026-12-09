# Automated SEC refresh

After separately authorized deployment and database migration, use the existing
tools profile to manage membership and run a manual refresh.

```sh
docker compose --profile tools run --rm universe add AAPL
docker compose --profile tools run --rm universe list
docker compose --profile tools run --rm refresh --dry-run
docker compose --profile tools run --rm refresh
```

Use `--only AAPL` or an exact stored CIK to restrict the run. Inspect the audit
history through an authorized read-only PostgreSQL connection.

```sql
SELECT * FROM refresh_runs ORDER BY id DESC LIMIT 10;
SELECT * FROM refresh_items WHERE run_id = 123 ORDER BY cik;
```

Exit 0 means success, 1 means partial or failed, and 2 means invalid usage
or an unresolved company. Exit 75 means normal maintenance-lock contention
and should never trigger a failure alert. An interrupted run left in
`running` becomes `abandoned` the next time a refresh takes the lock.

Production SEC operations must use the maintenance lock. Avoid
`--entrypoint` overrides, `docker compose exec`, and host virtual environments
for SEC operations. The request pacer is process-local. Three simultaneous
processes can collectively exceed five requests per second.

## Example systemd configuration

This PR enables no timer. Enabling scheduling, migrating the production
database, and deploying each require separate owner authorization. Schedule
refresh only after PR-3 removes Telegram's own SEC refresh, or keep the
two operations at least one hour apart. Bogotá stays on UTC−5 year-round.

Example service `trusty-sec-refresh.service`:

```ini
[Unit]
Description=Trusty SEC refresh

[Service]
Type=oneshot
WorkingDirectory=/path/to/trusty
ExecStart=docker compose --profile tools run --rm refresh --trigger scheduled
SuccessExitStatus=75
```

Example timer `trusty-sec-refresh.timer`:

```ini
[Timer]
OnCalendar=*-*-* 06:15:00 America/Bogota
Persistent=true
RandomizedDelaySec=300

[Install]
WantedBy=timers.target
```

After authorized setup, verify the next execution with
`systemctl list-timers trusty-sec-refresh.timer`.

## Verification and recovery

Once a week, run a full verification for tracked tickers with the manual
ingest service, repeating the ticker argument as needed.

```sh
docker compose --profile tools run --rm ingest --ticker AAPL --ticker MSFT
```

Manual ingestion parses unchanged responses. A change to `mapping.py` does
not automatically re-parse unchanged SEC responses, so run manual
ingestion for affected companies. Review circuit-breaker failures using the
run abort reason and per-company dispositions. Exit 75 can be retried
after the current lock holder completes.

In later PR-3, Telegram should read completed `refresh_runs` and
`refresh_items` for its digest.
