"""Production ingestion, separate from the resource-free M1 inspector."""

from dagster import AssetExecutionContext, Config, MaterializeResult, asset, define_asset_job
from pydantic import Field, field_validator

from jobs_orchestrator.resources.gdelt_storage import GdeltStorageResource
from .manifest import GkgBatchRef
from .pipeline import ingest_latest, ingest_pinned


class GkgBatchRefConfig(Config):
    source_url: str
    expected_size_bytes: int = Field(strict=True)
    expected_md5: str

    def to_batch_ref(self) -> GkgBatchRef:
        return GkgBatchRef(self.source_url, self.expected_size_bytes, self.expected_md5)


class GkgIngestConfig(Config):
    bucket: str = "jobs_data_platform_prod"
    temp_dir: str | None = None
    # An omitted pin means manual latest; an explicitly null pin is invalid.
    pinned_batch: GkgBatchRefConfig | None = Field(default_factory=lambda: None)

    @field_validator("pinned_batch")
    @classmethod
    def require_ref_if_supplied(cls, value: GkgBatchRefConfig | None) -> GkgBatchRefConfig:
        if value is None:
            raise ValueError("Omit pinned_batch to ingest the latest batch; a supplied pin must be a batch reference")
        return value


@asset(group_name="gdelt_gkg")
def gdelt_gkg_ingest(context: AssetExecutionContext, config: GkgIngestConfig, gdelt_storage: GdeltStorageResource) -> MaterializeResult:
    def log_batch(batch: GkgBatchRef) -> None:
        context.log.info(f"Resolved Phase 1 GDELT batch ID: {batch.timestamp:%Y%m%d%H%M%S}:gkg:english")

    if config.pinned_batch is None:
        metadata = ingest_latest(gdelt_storage, config.bucket, config.temp_dir, on_batch=log_batch)
    else:
        batch = config.pinned_batch.to_batch_ref()
        log_batch(batch)
        metadata = ingest_pinned(batch, gdelt_storage, config.bucket, config.temp_dir)
    if metadata["status"] in {"complete", "already_complete"}:
        metadata = {**metadata, "archive_bucket": config.bucket}
    return MaterializeResult(metadata=metadata)


gdelt_gkg_ingest_job = define_asset_job(
    "gdelt_gkg_ingest_job", selection=[gdelt_gkg_ingest], tags={"workload": "gdelt_gkg_ingest"}
)
