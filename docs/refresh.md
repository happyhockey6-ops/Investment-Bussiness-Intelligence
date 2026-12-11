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
and should never trigger a failure alert.

Production SEC operations must use the maintenance lock. Avoid
`--entrypoint` overrides, `docker compose exec`, and host virtual environments
for SEC operations. The request pacer is process-local. Three simultaneous
processes can collectively exceed five requests per second.

## Audit lifecycle and interruptions

Each company has a committed running item before its first SEC request.
Ingestion commits the financial rows, endpoint evidence and write counts in
the same transaction as the item's transition to changed or unchanged.
At that point metrics are pending and the item timestamp records financial
completion. The metric transaction commits its builds, verification records,
and metric status together. The CLI then records final completion time and
duration. Reuse through audit records requires a successful, finalized item,
matching policy manifest, and coverage of current input watermarks.

SIGTERM and Python interruptions finalize the run as failed with reason
`interrupted` before propagating the interruption. If a process stops before
it can record that outcome, the next refresh reconciles stale runs under the
maintenance lock. Running items become interrupted. Pending metric phases
become interrupted while preserving committed financial evidence. If the
metric transaction already committed, its status and checks survive. Checks
from an item interrupted before finalizing its duration are excluded from
audit-based reuse. The run
becomes abandoned, and company counts are recomputed from committed items.
Compare the recorded total with `companies_planned` to find work that never
started. HTTP attempt counts after a hard stop include the attempts durably
recorded as of the last completed item.

Endpoint dispositions distinguish `not_fetched` (no request),
`fetch_failed` (HTTP or transport failure), `unavailable` (SEC 404), and
`fetched` (received and hashed without archiving). Archival records
`archived` or `baseline_unusable` if the previous baseline could not be
reused. `unchanged` retains the existing committed source document ID.
An archive can survive a rolled-back transaction. Its digest remains in
the audit item, and its uncommitted document ID is cleared.

To reconstruct a changed item's writes, match
`financial_data.source_document_id` to `companyfacts_source_document_id` and
`filings.source_document_id` to `submissions_source_document_id`. Use the
match for endpoints archived by that item. An unchanged endpoint references
prior evidence and contributes zero new writes. The item's facts and filings
counts record the writes that committed in its financial transaction.

## Example systemd configuration

This PR enables no timer. Enabling scheduling, migrating the production
database, and deploying each require separate owner authorization. For example, schedule refresh at 06:15 and Telegram at 07:30 in
America/Bogota. Set `IBI_TELEGRAM_TIMEZONE=America/Bogota` for Telegram.
Bogotá stays on UTC−5 year-round.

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

Telegram reads audited refresh history without contacting the SEC. Running
runs remain eligible after they finish. A per-recipient receipt records
each terminal run delivered. A full backlog carries forward without an
expiration date. Incomplete history always carries a warning.

`IBI_TELEGRAM_WATCHLIST` optionally filters displayed tracked companies.
`IBI_TELEGRAM_LOOKBACK_DAYS` is deprecated and ignored. Deployment requires
separate owner approval for a verified backup, migrations `a19e4f683b21`,
`e36a91d52b74` and `ab6d47c903e1`, and deployment of the reviewed build.
