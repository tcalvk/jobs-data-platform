# Jobs Orchestrator

`serpapi_load_jobs` validates one incoming SerpApi JSONL object, appends it to
the raw BigQuery table in one load job, then moves that exact GCS generation to
archive or reject. Delivery is at-least-once: retries after a successful load
can append duplicates, which downstream dbt must deduplicate.

## Local demo development

Use Python 3.11 (or compatible Python 3.12) and install this project separately:

```bash
cd orchestration/jobs_orchestrator
python3.11 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -e .
gcloud auth application-default login
cp .env.dev.example .env.dev
```

Fill `.env.dev` with demo-only values; it is gitignored. Export the bootstrap
environment value so definitions can load that file:

```bash
DAGSTER_ENVIRONMENT=dev .venv/bin/dagster dev
```

Open <http://localhost:3000>, enable `serpapi_load_jobs_sensor`, and use
**Evaluate now** for a smoke check. Its normal minimum polling interval is four
hours. The configured bucket must already exist. The producer owns
`serpapi/incoming/`; this asset creates archive/reject marker objects only.
It never creates buckets, datasets, tables, or the incoming marker.

`BQ_RAW_TABLE_ID` must be fully qualified and match `GCP_PROJECT_ID`. The raw
table must already have this practical schema:

```sql
created_at TIMESTAMP,
job_data JSON,
query_version_id INT64,
gcs_uri STRING
```

Transformed JSONL uses `/var/tmp/jobs-orchestrator`, with disk use proportional
to the largest source object plus transformation overhead. Provision it
accordingly. BigQuery upload requests time out after 60 seconds and job
completion waits time out after 10 minutes; those failures use the normal
three-attempt retry policy. Invalid UTF-8, malformed/non-object JSON, blank-only files, and
non-`.jsonl` files move to reject. If a reject move fails, the source remains
incoming: fix the storage failure and manually re-execute that generation.

Per-file Slack rejection notifications are optional. They are attempted only
after the reject copy, reject metadata patch, and source-generation deletion
succeed; Slack failures are logged and never change the rejection result. Set
`SLACK_NOTIFICATIONS_ENABLED=true` and `SLACK_WEBHOOK_URL` to a secret standard
Slack Incoming Webhook URL to enable them. The URL must use HTTPS and Slack's
standard `/services/...` webhook path. `SLACK_NOTIFICATION_TIMEOUT_SECONDS`
defaults to 3 and must be greater than 0 and at most 10 seconds.
Optionally set `DAGSTER_WEB_URL` to the real Dagster UI base URL to add a run
link. Malformed URLs, unsupported schemes, credentials, queries, and fragments
are safely omitted without suppressing the Slack notification. Never put the
webhook URL in Git. Slack HTTP redirects are refused so the secret URL and
message payload are never forwarded to another URL.

## GDELT Phase 2 Kafka pilot (off by default)

The Phase 1 asset and its latest-only sensor are unchanged. For separately
approved live publishing or exact-batch replay involving Kafka and GCS traffic, set `GDELT_KAFKA_PUBLISH_ENABLED=true`,
`GDELT_KAFKA_ARCHIVE_BUCKET` to the authorized Phase 1 bucket, and
`GDELT_KAFKA_BOOTSTRAP_SERVERS` to the private Kafka broker `host:port` in the
Dagster code-server and run-worker environments. Kafka must have a pre-created
`gdelt.articles` topic and a broker/topic limit of at least 16 MiB. Use the
existing GCS storage resource's ADC; publishing only needs object GET.

Live publishing is opt-in and the sensors default to stopped. There is no automatic live batch or time limit: an operator must attend any separately approved window and stop it within its approved boundaries. Manual launches, reexecutions, queued runs, and in-flight sensor ticks also require attention. The previous pilot approval does not authorize a new window; see the [manual shutdown procedure](../../streaming/pilot-runbook.md#step-5--manual-shutdown).

For manual replay, launch `gdelt_kafka_replay_job` with exact archived batch IDs
(not a date range, wildcard, or latest pointer). The sensor can remain stopped.

```yaml
ops:
  gdelt_kafka_publish_replay:
    config:
      batch_ids: ["20261024020000:gkg:english"]
```

The job accepts 1–5 distinct contract-v1 batches, up to 50 MiB compressed and
100,000 rows per batch, and up to 100 MiB compressed and 250 MiB decoded across
the entire run. Each batch needs its exact success receipt and immutable archive
lineage. The job reads the receipt and parsed payload and checks raw object
metadata; it never lists, reads the raw ZIP, calls GDELT, or writes to GCS. All
selected payloads (checksums, row envelopes, and counts) are checked before any
Kafka messages are sent. Each message is the original Phase 1 JSON row bytes
without the JSONL newline, keyed by `source_columns.gkg_record_id`.

A valid single batch larger than the standard replay budget is still recoverable
without raising the automatic path: rerun `gdelt_kafka_replay_job` for that exact
batch with an explicit, manually reviewed budget. The budget is a hard cap, not a
target, and the temporary copy still has to fit on the worker's disk.

```yaml
ops:
  gdelt_kafka_publish_replay:
    config:
      batch_ids: ["20261024020000:gkg:english"]
      large_batch:
        max_compressed_mib: 200
        max_decoded_mib: 1024
```

`archive_bucket` is recorded on each successful Phase 1 materialization, so a
valid run that supplied its bucket through `{"env": ...}` config records its
resolved identity. The live path checks older materializations against provable
archive bucket identity; otherwise use exact batch replay.

The automatic live path follows `gdelt_gkg_ingest` **materializations**. Phase 1
commits its success receipt before Dagster records that materialization, so a
worker lost between those steps leaves a committed receipt with no event for the
sensor to select. `gdelt_kafka_phase1_failure_sensor` (also stopped by default)
logs a warning for failed Phase 1 runs and points at the run log line naming the
resolved batch ID (it is a sensor log only, not an external notification). To recover that exact batch, use manual replay above; do not infer
missing batches from a latest pointer. If replay reports no matching success
receipt, the batch was not committed and is a Phase 1 gap, not a publish task.

The live cursor means **dispatched**, not published. To recover an exact committed
batch, use the replay job above after separate authorization. Kafka producer idempotence and broker acknowledgements
apply within one producer session. Some rows may already have been acknowledged
when a run fails, so a re-execution or replay is at-least-once and may duplicate
Kafka/bronze records. Silver only deduplicates within its configured window.

## Ubuntu standalone deployment

`deploy/` provides templates for one localhost-bound gRPC code server, daemon,
and webserver. This is neither a container nor a production cutover.

1. Verify Python 3.11 and the pinned Dagster compatibility; create a `dagster`
   user and check out the repository at `/opt/jobs-data-platform`.
2. Use a compatible `/opt/jobs-data-platform/.venv`, create
   `/var/lib/dagster/storage`, `/var/lib/dagster/compute_logs`, and
   `/etc/jobs-orchestrator`, all with restrictive `dagster` ownership.
3. Install `deploy/dagster.yaml.example` as `$DAGSTER_HOME/dagster.yaml` and
   `deploy/workspace.yaml.example` as `/var/lib/dagster/workspace.yaml`.
4. Copy `deploy/environment.example` to `/etc/jobs-orchestrator/environment`
   outside Git, complete its environment contract, and point
   `GOOGLE_APPLICATION_CREDENTIALS` to a `dagster`-owned service-account file
   with mode `0600` or stricter. Keep the environment file equally restricted.
5. Install the three systemd templates, run `systemctl daemon-reload`, enable,
   and start them. Use an SSH tunnel to access the localhost-only UI unless a
   separately secured reverse proxy is introduced.

SQLite storage must be local persistent disk, never a network filesystem. Back
up `/var/lib/dagster/storage` only while services are stopped or with a
SQLite-safe method. The service account needs bucket-scoped
`storage.objects.list/get/create/delete/update`, project-level
`bigquery.jobs.create`, and destination permissions `bigquery.tables.get` and
`bigquery.tables.updateData`. Provision resources and permissions manually.
