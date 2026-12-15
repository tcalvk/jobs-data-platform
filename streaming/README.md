# GDELT Phase 2 streaming ([PBP-547](https://corsaire.atlassian.net/browse/PBP-547))

Phase 1 remains the archive of record. The Phase 2 publisher reads committed parsed English GKG batches after their Phase 1 success receipt exists. The Kafka and Flink stack is opt-in and independent of the Dagster deployment. It has no role in detecting or recovering batches missed by Phase 1.

| Topic | Contents |
| --- | --- |
| `gdelt.articles` | Phase 1 parsed JSON records, keyed by GKG record ID |
| `gdelt.articles.normalized` | All successfully normalized articles (future bronze input) |
| `gdelt.workforce_news` | Filtered and deduplicated candidate articles about hiring, layoffs, and other workforce changes (future silver input) |

The workforce filter classifies candidate articles, not verified workforce events. Source metadata provides the signals; there is no article scraping or story clustering. Workforce deduplication uses a configurable time window and checks the GKG record ID or canonical article URL among qualifying articles. An earlier nonmatching record does not block a later qualifying record. Similar headlines alone are not a reason to merge records. A replay can repeat normalized output by design; outside the deduplication window, it can also repeat workforce output. Kafka retention is configurable and short; use the GCS archive for durable replay.

Publisher setup, receipt validation, exact batch replay, and the explicit budget for an unusually large single archived batch are documented in the [Dagster orchestrator README](../orchestration/jobs_orchestrator/README.md). Do not republish from the GCS archive without that receipt-backed path.

## Pilot live publishing and shutdown

Live publishing is opt-in and has no automatic batch or time limit. A new pilot requires separate approval and an attending operator. Follow the [manual shutdown procedure](pilot-runbook.md#step-5--manual-shutdown), including draining queued and active work before removing the launcher network; stopping sensors alone does not stop in-flight ticks or workers.

## Local and pilot environments

Use an isolated Docker Compose project and local fixtures for development. Fixtures exercise the Phase 1 envelope without reading GCS. Do not attach local tests to the existing Dagster stack or the eventual Tangent Kafka network. A local worker restart and fixture replay demonstrate processing recovery, not continuous live operation or a production freshness SLA.

Check the local Docker context and rendered configuration before starting the stack:

```sh
docker context show
docker compose -f streaming/compose.yaml config --quiet
```

Build `flink/target/gdelt-streaming.jar` with Maven and JDK 17, then start the services explicitly. If Maven isn't installed on the host, use the [Docker Maven command](flink/README.md#build-and-submit). That README also documents both versioned output schemas.

```sh
mvn -f streaming/flink/pom.xml clean package
FLINK_START_MODE=fresh docker compose -f streaming/compose.yaml --project-name gdelt-local up -d --build
docker compose -f streaming/compose.yaml --project-name gdelt-local ps
```

The project's private network is `gdelt-local_gdelt`; Kafka is `kafka:9092` from an attached container. No host port mapping is required for fixture tests or Flink diagnostics. Do not use a Tangent or remote Docker context for local tests. In a pilot, the steady-state container limits total 3 CPUs and 3.75 GiB memory; the temporary topic initializer adds up to 0.5 CPU and 256 MiB. These are limits, not measured usage. Kafka defaults to 24 hours and 128 MiB per partition (one partition per article topic); retention is not a filesystem quota.

To test both output topics, replay, and checkpoint recovery in a fresh disposable project, see the [local smoke test](tests/README.md). It starts and cleans up its own stack; do not start `gdelt-local` first if you only want the smoke test.

## Restart and retained state

Kafka data and Flink state persist in separate Compose volumes. An ordinary worker failure is retried by the running Flink JobManager. **A JobManager or full-stack replacement requires explicit restore**; do not assume that starting a new application will find the prior checkpoint automatically. Use `FLINK_START_MODE=fresh` only for a new stack with unused Flink storage. Don't use `docker compose restart jobmanager` for recovery: it doesn't apply updated environment variables. Query Flink over the private network before stopping when possible:

```sh
docker compose -f streaming/compose.yaml --project-name gdelt-local exec -T jobmanager \
  curl -fsS http://localhost:8081/jobs/overview
# Replace JOB_ID with the running job ID; record latest.completed.external_path.
docker compose -f streaming/compose.yaml --project-name gdelt-local exec -T jobmanager \
  curl -fsS http://localhost:8081/jobs/JOB_ID/checkpoints
```

Without a REST response after an abrupt stop, a nonempty `chk-*/_metadata` file alone does **not** establish that a checkpoint completed, is the newest completed checkpoint, or is usable. Filesystem timestamps do not establish completion order. Preserve both volumes and investigate against captured Flink checkpoint/HA metadata or logs; if a suitable restore point cannot be proved, stop and escalate rather than guessing or starting fresh. `down` without `-v` preserves named volumes, but removing a network can break the shared Dagster run launcher; follow the coordinated drain in the runbook first. Set `FLINK_RESTORE_PATH` to the verified checkpoint or savepoint URI when starting the replacement application:

```sh
docker compose -f streaming/compose.yaml --project-name gdelt-local down
FLINK_START_MODE=restore FLINK_RESTORE_PATH='file:///opt/flink/pilot-state/checkpoints/JOB_ID/chk-N' \
  docker compose -f streaming/compose.yaml --project-name gdelt-local up -d
```

Validate that the replacement job is running and has produced a new completed checkpoint before republishing or resuming Dagster. Never keep using an old restore path for repeated restarts. Flink retains only the two newest checkpoints (`execution.checkpointing.num-retained: 2`), so confirm the chosen path still contains a readable `_metadata`; an older path may already be pruned. Checkpoints from earlier job namespaces and retained savepoints can accumulate; delete only reviewed paths that are not in use and are no longer needed for rollback.

### Host restart and local HA overlays

The base Compose file uses `restart: "no"` and the manual procedure above. Changing only that policy is unsafe: the manual JobManager refuses a second launch and a configured checkpoint URI becomes stale. Kafka may expire restored offsets during downtime; `auto.offset.reset=none` fails rather than silently skipping data.

Dagster can restart independently. Its live sensor advances its cursor when it requests a run, not when publishing succeeds; it does not check Flink readiness. During an outage, a launched publisher can fail (or publish into Kafka while Flink is unavailable), and the sensor will not automatically retry a failed run. Check sensor ticks, queued/active/failed publisher runs and their materialization IDs, then reconcile each with acknowledged publishing and retained Kafka offsets. Retry the appropriate failed run or use the documented exact receipt-backed replay; partial delivery can create duplicates. A RUNNING Flink job alone is not proof that a fresh checkpoint exists or that prior publishes were complete.

**Local experiment only**, not rollout instructions. Use the [disposable tests](tests/README.md) or the same isolated local project throughout. Overlay names below are additional `-f` arguments after `-f compose.yaml`, in order. Never run two JobManagers or delete volumes/markers to bypass a refusal.

1. Pause publishers, verify the manual completed checkpoint URI and retained Kafka offsets, then `stop taskmanager jobmanager`. Allow space for a full Flink volume copy. Set `FLINK_RESTORE_PATH` to that URI. With `compose.ha.yaml` + `compose.migrate.yaml`, run `up -d --build`. Migration waits for healthy ZooKeeper, copies stopped manual state to an unused `flink-rollback` volume, then claims the original volume for a one-shot fixed-ID bootstrap. The claim is **not** proof of success.
2. Verify REST reports the expected restore and a new completed checkpoint under job `11111111111111111111111111111111`. Unset the URI and use **only** `compose.ha.yaml` over base for `up -d --no-deps jobmanager` and subsequent operation. Confirm native restore (`is_savepoint=false`) and another completed checkpoint before resuming. Kafka, ZooKeeper and both Flink services now use `unless-stopped`. Preserve both ZooKeeper volumes, Kafka data and Flink state. Missing HA pointers or files require investigation, not fresh startup. One host and one ZooKeeper are still single points of failure.
3. **Failed bootstrap before a native checkpoint:** keep publishers paused. With the HA overlay stop `taskmanager jobmanager zk` and confirm all three are stopped. Preserve failed state. Verify the snapshot completed, the recorded manual checkpoint is still appropriate and its offsets remain available. Set `FLINK_RESTORE_PATH` to that original URI. Use **only** `compose.rollback.yaml` over base and `up -d --no-deps jobmanager taskmanager` with Kafka still running. Both processes now use the snapshot as writable manual state; keep this overlay for manual restores and update the URI each time. Verify REST restore and a new checkpoint; reconcile possible duplicates before resuming. If the copy failed before the claim, use verified original manual state via base restore only after confirming it was never claimed. If uncertain, stop and investigate; do not retry migration or switch back to stale HA state.

See [the pilot runbook](PILOT.md) for the budget approval, rollout guardrails, and live evidence required before deciding whether to keep the pipeline running on Tangent. Iceberg writes are Phase 3; BigQuery, dbt, and Evidence integration are Phase 4.
