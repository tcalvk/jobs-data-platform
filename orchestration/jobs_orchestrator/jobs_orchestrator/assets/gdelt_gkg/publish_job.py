"""Opt-in Phase 2 jobs, isolated from Phase 1 ingestion and its sensor."""

from dataclasses import asdict
import os
import re

from dagster import (
    AssetKey,
    AssetRecordsFilter,
    Config,
    DefaultSensorStatus,
    Failure,
    MetadataValue,
    OpExecutionContext,
    RunConfig,
    RunFailureSensorContext,
    RunRequest,
    SensorEvaluationContext,
    SensorResult,
    SkipReason,
    job,
    op,
    run_failure_sensor,
    sensor,
)
from pydantic import Field, field_validator, model_validator

from jobs_orchestrator.resources.gdelt_storage import GdeltStorageResource
from .ingest_asset import GkgIngestConfig, gdelt_gkg_ingest_job
from .publisher import CONTRACT_VERSION, MAX_LARGE_REPLAY_MIB, TOPIC, LargeBatchBudget, publish_archived, validate_batch_ids

PHASE1_ASSET = AssetKey("gdelt_gkg_ingest")
PAGE_SIZE = 4
_REJECTED = {"rejected", "already_rejected"}
_COMPLETE = {"complete", "already_complete"}
_GUARD = "GDELT_KAFKA_PUBLISH_ENABLED"
_INITIAL_CURSOR = "GDELT_KAFKA_START_AFTER_STORAGE_ID"


def _enabled() -> bool:
    return os.getenv(_GUARD, "").strip().lower() == "true"


def _settings() -> tuple[str, str]:
    if not _enabled():
        raise Failure(f"GDELT Kafka publishing is disabled ({_GUARD} must be true)")
    bucket = os.getenv("GDELT_KAFKA_ARCHIVE_BUCKET", "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]", bucket):
        raise Failure("Set GDELT_KAFKA_ARCHIVE_BUCKET to the authorized Phase 1 archive bucket")
    bootstrap = os.getenv("GDELT_KAFKA_BOOTSTRAP_SERVERS", "")
    endpoints = bootstrap.split(",")
    if len(endpoints) > 5 or any(not _host_port(item) for item in endpoints):
        raise Failure("Set GDELT_KAFKA_BOOTSTRAP_SERVERS to the approved private Kafka host:port endpoint(s)")
    return bucket, bootstrap


def _host_port(endpoint: str) -> bool:
    match = re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}:([0-9]{1,5})", endpoint)
    return bool(match and 1 <= int(match[1]) <= 65535)


def _cursor_value(cursor: str | None) -> int:
    # No implicit catch-up: the operator must choose a cutover storage ID.
    value = os.getenv(_INITIAL_CURSOR, "") if cursor is None else cursor
    if not re.fullmatch(r"(?:0|[1-9][0-9]{0,18})", value) or int(value) >= 2**63:
        raise Failure(f"Set a valid Dagster storage ID in the sensor cursor or {_INITIAL_CURSOR}")
    return int(value)


def _value(record, name):
    materialization = record.asset_materialization
    item = materialization.metadata.get(name) if materialization is not None else None
    return item.value if item is not None else None


def _find_materialization(instance, storage_id):
    records = instance.fetch_materializations(
        AssetRecordsFilter(asset_key=PHASE1_ASSET, storage_ids=[storage_id]), limit=1
    ).records
    return records[0] if records and records[0].storage_id == storage_id else None


def _legacy_archive_bucket(instance, record) -> str:
    # Only historical literal overrides or the Phase 1 default are provable.
    # Do not resolve a historical env reference using today's environment.
    parent = instance.get_run_by_id(record.event_log_entry.run_id)
    if parent is not None and parent.job_name == gdelt_gkg_ingest_job.name and "solids" not in parent.run_config:
        try:
            source_config = parent.run_config.get("ops", {}).get("gdelt_gkg_ingest", {}).get("config", {})
            value = source_config.get("bucket", GkgIngestConfig().bucket)
            if isinstance(value, str):
                return value
        except AttributeError:
            pass
    raise Failure("Cannot prove the archive bucket for this legacy materialization; confirm it and use exact batch replay")


class LivePublishConfig(Config):
    phase1_storage_id: int = Field(strict=True, gt=0)


class LargeBatchConfig(Config):
    max_compressed_mib: int = Field(strict=True, ge=1, le=MAX_LARGE_REPLAY_MIB)
    max_decoded_mib: int = Field(strict=True, ge=1, le=MAX_LARGE_REPLAY_MIB)


class ReplayPublishConfig(Config):
    batch_ids: list[str]
    large_batch: LargeBatchConfig | None = None

    @field_validator("batch_ids")
    @classmethod
    def exact_batches(cls, value: list[str]) -> list[str]:
        validate_batch_ids(value)
        return value

    @model_validator(mode="after")
    def single_large_batch(self):
        if self.large_batch is not None and len(self.batch_ids) != 1:
            raise ValueError("The large replay budget requires exactly one batch ID")
        return self


def _publish(context, gdelt_storage, bucket, bootstrap, batch_ids, *, expected_row_count=None, large_batch=None):
    context.log.info(f"Publishing receipt-backed GDELT batch IDs to {TOPIC}: {', '.join(batch_ids)}")
    if large_batch is not None:
        context.log.info(f"Manual large replay budget: {large_batch.max_compressed_mib} MiB compressed, "
                         f"{large_batch.max_decoded_mib} MiB decoded")
    batches = publish_archived(gdelt_storage.storage_client, bucket, bootstrap, batch_ids,
                               expected_row_count=expected_row_count, large_batch=large_batch)
    context.add_output_metadata({
        "topic": TOPIC,
        "acknowledged_rows": sum(batch.row_count for batch in batches),
        "batches": MetadataValue.json([asdict(batch) for batch in batches]),
    })


@op(pool="gdelt_kafka_publish")
def gdelt_kafka_publish_live(context: OpExecutionContext, config: LivePublishConfig, gdelt_storage: GdeltStorageResource):
    bucket, bootstrap = _settings()
    record = _find_materialization(context.instance, config.phase1_storage_id)
    if record is None:
        raise Failure("Phase 1 materialization no longer available; verify the exact batch ID for manual replay")
    status = _value(record, "status")
    if not isinstance(status, str) or status not in _COMPLETE:
        raise Failure("Only a complete Phase 1 materialization can be published")
    batch_id, contract_version, row_count = (_value(record, name) for name in ("batch_id", "contract_version", "row_count"))
    if (not isinstance(batch_id, str) or type(contract_version) is not int or contract_version != CONTRACT_VERSION
            or type(row_count) is not int or row_count < 0):
        raise Failure("Phase 1 materialization has invalid batch metadata or an unsupported contract")
    validate_batch_ids([batch_id])
    source_bucket = (_value(record, "archive_bucket") if "archive_bucket" in record.asset_materialization.metadata
                     else _legacy_archive_bucket(context.instance, record))
    if source_bucket != bucket:
        raise Failure("Phase 1 materialization does not identify the authorized archive bucket")
    _publish(context, gdelt_storage, bucket, bootstrap, [batch_id], expected_row_count=row_count)


@op(pool="gdelt_kafka_publish")
def gdelt_kafka_publish_replay(context: OpExecutionContext, config: ReplayPublishConfig, gdelt_storage: GdeltStorageResource):
    bucket, bootstrap = _settings()
    large_batch = (LargeBatchBudget(config.large_batch.max_compressed_mib, config.large_batch.max_decoded_mib)
                   if config.large_batch is not None else None)
    _publish(context, gdelt_storage, bucket, bootstrap, config.batch_ids, large_batch=large_batch)


@job(tags={"workload": "gdelt_kafka_publish"})
def gdelt_kafka_live_job():
    gdelt_kafka_publish_live()


@job(tags={"workload": "gdelt_kafka_publish"})
def gdelt_kafka_replay_job():
    gdelt_kafka_publish_replay()


@sensor(job=gdelt_kafka_live_job, minimum_interval_seconds=300, default_status=DefaultSensorStatus.STOPPED)
def gdelt_kafka_live_sensor(context: SensorEvaluationContext) -> SensorResult | SkipReason:
    if not _enabled():
        return SkipReason(f"GDELT Kafka publishing is disabled ({_GUARD} must be true)")
    _settings()
    after = _cursor_value(context.cursor)
    if context.cursor is None and after and _find_materialization(context.instance, after) is None:
        raise Failure(f"{_INITIAL_CURSOR} must point to a retained Phase 1 materialization or be 0")
    page = context.instance.fetch_materializations(
        AssetRecordsFilter(asset_key=PHASE1_ASSET, after_storage_id=after), limit=PAGE_SIZE, ascending=True
    )
    latest = after
    for record in page.records:
        latest = record.storage_id
        status = _value(record, "status")
        if isinstance(status, str) and status in _REJECTED:
            continue
        # Unknown metadata is not silently discarded; the corresponding job
        # fails visibly and cannot touch GCS. Run keys dedup a repeated tick.
        request = RunRequest(
            run_key=f"phase1-materialization:{latest}",
            tags={"gdelt/phase1_storage_id": str(latest)},
            run_config=RunConfig(ops={"gdelt_kafka_publish_live": LivePublishConfig(phase1_storage_id=latest)}),
        )
        # Dispatch at most one run per tick. If the sensor is stopped during
        # Dagster submission, its cursor cannot step over remaining successes.
        # This is not an ACK; a failed run is re-executable with the same ID.
        return SensorResult(run_requests=[request], cursor=str(latest))
    return SensorResult(cursor=str(latest), skip_reason="No eligible Phase 1 materializations in this page")


@run_failure_sensor(monitored_jobs=[gdelt_gkg_ingest_job], minimum_interval_seconds=300,
                    default_status=DefaultSensorStatus.STOPPED)
def gdelt_kafka_phase1_failure_sensor(context: RunFailureSensorContext):
    # Dagster-only alert; a failure is not evidence that a receipt exists.
    context.log.warning(
        f"GDELT Phase 1 run {context.dagster_run.run_id} failed. A committed receipt may lack a materialization. "
        "Check the run log for 'Resolved Phase 1 GDELT batch ID'; if known, use exact batch replay to verify the receipt."
    )
