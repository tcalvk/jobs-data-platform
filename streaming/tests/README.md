# Local Kafka / Flink smoke test

Offline entrypoint guard tests require only Python and standard Unix utilities:
`python3 -m unittest discover -s streaming/tests -p 'test_*.py'`. They simulate
the mount and Flink process; they do not validate checkpoint contents or recovery.

From the repository root, with Python 3.9+ and Docker Compose on a disposable **local** Docker engine:

```sh
docker context ls
python3 streaming/tests/smoke.py --local --context desktop-linux
```

Replace `desktop-linux` with your local Unix-socket context. Do not use an SSH/TCP context, a Unix socket that proxies a remote engine, or the pilot host. The script builds or pulls the images defined in `streaming/compose.yaml`; it uses no GCS, Dagster, external Kafka broker, or exposed host ports. It creates a new `gdelt-smoke-<uuid>` Compose project, rejects pre-existing project resources and shared mounts, and removes only that project's containers, network, and volumes on exit. If cleanup fails, it prints the project-specific command to retry.

The test publishes two consecutive 15-minute Phase 1 JSONL fixture batches with their GKG record IDs as Kafka keys. It compares normalized and workforce output, including the nonmatching theme, duplicate record ID, canonical URL variant, separate articles with the same headline, and blank URL fallback. It replays just the first batch and checks that normalized output repeats without repeating workforce output. After a fresh, completed checkpoint it forces the TaskManager down and publishes the next batch during the outage. It verifies that the same Flink job restores from that checkpoint or a newer one, drains the queued batch, and keeps the deduplication state. This tests checkpoint recovery and an in-window replay, not exactly-once Kafka delivery.

Pass `--phase-timeout SECONDS` to adjust the default 180-second polling budget per phase. On failure the harness prints bounded Compose status and log tails before cleanup.

## Standalone recovery experiment (local only)

With the local Flink jar built, run `python3 streaming/tests/reboot.py --local --context desktop-linux`.
This migrates a verified manual checkpoint with the [local overlays](../README.md#host-restart-and-local-ha-overlays), switches to native ZooKeeper recovery, and tests leader loss. It verifies `unless-stopped` on the four long-running project containers and starts them concurrently by ID without Compose ordering. It checks checkpoint progress, row identities, deduplication and refusal on missing checkpoint files or ZooKeeper pointers. It does not restart Docker or test actual host boot.

Add `--publish-during-leader-loss` to send the second batch while the JobManager
is down but the worker survives. At-least-once redeliveries are accepted; missing or unexpected identities are not.

Run separately with `--failed-bootstrap` to withhold workers, interrupt migration before the first native checkpoint, explicitly restore the pre-migration snapshot via `compose.rollback.yaml`, and require a new manual checkpoint.
