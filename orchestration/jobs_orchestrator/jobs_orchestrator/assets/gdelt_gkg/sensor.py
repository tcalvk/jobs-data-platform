"""Observe only the latest GDELT GKG manifest, without looking up missed batches."""

from dataclasses import asdict

from dagster import (
    DefaultSensorStatus,
    RunConfig,
    RunRequest,
    SensorEvaluationContext,
    SensorResult,
    SkipReason,
    sensor,
)

from .download import fetch_latest
from .ingest_asset import GkgBatchRefConfig, GkgIngestConfig, gdelt_gkg_ingest_job


@sensor(
    job=gdelt_gkg_ingest_job,
    minimum_interval_seconds=300,
    default_status=DefaultSensorStatus.STOPPED,
)
def gdelt_gkg_latest_sensor(context: SensorEvaluationContext) -> SensorResult | SkipReason:
    batch = fetch_latest()
    # The cursor records observation, not ingestion success. Fixed-width UTC
    # timestamps sort chronologically, so feed rollbacks do not produce runs.
    observed = batch.timestamp.isoformat()
    if context.cursor is not None and observed <= context.cursor:
        return SkipReason("Latest GDELT GKG batch is not newer than the last observed batch.")

    request = RunRequest(
        run_key=observed,
        run_config=RunConfig(ops={
            "gdelt_gkg_ingest": GkgIngestConfig(pinned_batch=GkgBatchRefConfig(**asdict(batch))),
        }),
    )
    return SensorResult(run_requests=[request], cursor=observed)
