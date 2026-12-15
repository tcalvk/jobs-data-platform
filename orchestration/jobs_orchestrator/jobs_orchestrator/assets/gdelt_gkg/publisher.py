"""Read only exact Phase 1 successes and send their unchanged rows to Kafka."""

from dataclasses import dataclass
from datetime import datetime
import base64
import gzip
import hashlib
import json
from pathlib import Path
import re
import shutil
import tempfile
import zlib

from .contract import load_contract
from .manifest import GkgBatchRef
from .sample import MAX_UNCOMPRESSED_BYTES, MAX_ZIP_BYTES
from .storage import ArchiveStore, StorageConflict


TOPIC = "gdelt.articles"
CONTRACT_VERSION = 1
MAX_REPLAY_BATCHES = 5
MAX_RECEIPT_BYTES = 16 * 1024
MAX_PARSED_BYTES = 50 * 1024 * 1024
MAX_REPLAY_PARSED_BYTES = 100 * 1024 * 1024
MAX_REPLAY_JSONL_BYTES = 250 * 1024 * 1024
MAX_ROWS_PER_BATCH = 100_000
MIB = 1024 * 1024
# A v1 source row needs 26 separators; its JSON adds less than 1 KiB
# of envelope plus up to 6x the source bytes. 12 GiB exceeds that worst
# case plus gzip overhead and only applies to explicitly budgeted replay.
MAX_PHASE1_ROWS = MAX_UNCOMPRESSED_BYTES // 26
MAX_LARGE_REPLAY_MIB = 12 * 1024
TEMP_DISK_RESERVE_BYTES = 256 * MIB
# Match the pilot topic/broker limit and reserve space for Kafka record overhead.
# Phase 1 accepts 2 MiB raw rows, which can expand about six-fold in JSON.
KAFKA_RECORD_LIMIT = 16 * 1024 * 1024
MAX_MESSAGE_BYTES = KAFKA_RECORD_LIMIT - 1024
MAX_CHUNK_BYTES = KAFKA_RECORD_LIMIT
MAX_CHUNK_ROWS = 256
FLUSH_TIMEOUT_SECONDS = 35

_ENVELOPE_FIELDS = {"contract_version", "batch_id", "batch_timestamp_utc", "source_columns"}
_RECEIPT_FIELDS = {"contract_version", "batch_id", "batch_timestamp_utc", "source", "raw", "parsed",
                   "row_count", "accepted_row_count", "rejected_row_count", "completed_at_utc"}


class PublishError(RuntimeError):
    pass


@dataclass(frozen=True)
class PublishBatch:
    batch_id: str
    row_count: int
    receipt_generation: str
    parsed_generation: str
    parsed_sha256: str


@dataclass(frozen=True)
class LargeBatchBudget:
    max_compressed_mib: int
    max_decoded_mib: int

    def __post_init__(self):
        if any(type(n) is not int or not 1 <= n <= MAX_LARGE_REPLAY_MIB
               for n in (self.max_compressed_mib, self.max_decoded_mib)):
            raise ValueError(f"Large replay budgets must be whole MiB between 1 and {MAX_LARGE_REPLAY_MIB}")


def _batch_stamp(batch_id: str) -> str:
    match = re.fullmatch(r"([0-9]{14}):gkg:english", batch_id)
    if not match:
        raise ValueError("Expected an exact YYYYMMDDHHMMSS:gkg:english batch ID")
    stamp = match[1]
    timestamp = datetime.strptime(stamp, "%Y%m%d%H%M%S")
    if timestamp.minute % 15 or timestamp.second:
        raise ValueError("GDELT batch must be a UTC quarter-hour")
    return stamp


def validate_batch_ids(batch_ids: list[str]) -> list[str]:
    if not 1 <= len(batch_ids) <= MAX_REPLAY_BATCHES:
        raise ValueError(f"Supply 1–{MAX_REPLAY_BATCHES} exact GDELT batch IDs")
    stamps = [_batch_stamp(batch_id) for batch_id in batch_ids]
    if len(set(stamps)) != len(stamps):
        raise ValueError("Duplicate GDELT batch ID")
    return stamps


def _strict_json(payload: bytes):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate JSON key")
        return result

    def invalid_number(_):
        raise ValueError("Invalid JSON number")

    return json.loads(payload.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid_number)


def _archive_paths(stamp: str) -> tuple[str, str, str]:
    return (
        f"gdelt/receipts/contract_version={CONTRACT_VERSION}/{stamp}.success.json",
        f"gdelt/raw/{stamp}.gkg.csv.zip",
        f"gdelt/parsed/contract_version={CONTRACT_VERSION}/{stamp}.jsonl.gz",
    )


def _read_checked(blob, path):
    """Stream the original generation to disk, with a hard write limit and SHA-256."""
    size = int(blob.size)
    if shutil.disk_usage(path.parent).free < size + TEMP_DISK_RESERVE_BYTES:
        raise PublishError("Insufficient publisher temp space to preserve its 256 MiB reserve")
    digest = hashlib.sha256()
    count = 0
    with path.open("wb") as output:
        class BoundedFile:
            def write(self, chunk):
                nonlocal count
                count += len(chunk)
                if count > size:
                    raise StorageConflict("Object exceeds its generation's declared size")
                digest.update(chunk)
                return output.write(chunk)

        blob.download_to_file(BoundedFile(), raw_download=True, if_generation_match=blob.generation, retry=None)
    if count != size or digest.hexdigest() != (blob.metadata or {}).get("sha256"):
        raise StorageConflict("Object checksum/size conflict")


def _prepare_batch(store, root, stamp, expected_row_count, parsed_limit, max_rows, large_replay):
    receipt_name, raw_name, parsed_name = _archive_paths(stamp)
    receipt_blob = store.get(receipt_name)
    if receipt_blob is None:
        raise StorageConflict(f"No Phase 1 success receipt for {stamp}:gkg:english")
    receipt_path = root / "receipt.json"
    try:
        if (not re.fullmatch(r"[1-9][0-9]*", str(receipt_blob.generation))
                or not 0 < int(receipt_blob.size) <= MAX_RECEIPT_BYTES
                or receipt_blob.metadata.get("contract_version") != str(CONTRACT_VERSION)):
            raise ValueError()
        _read_checked(receipt_blob, receipt_path)
        receipt = _strict_json(receipt_path.read_bytes())
        if (set(receipt) != _RECEIPT_FIELDS
                or type(receipt["contract_version"]) is not int
                or receipt["contract_version"] != CONTRACT_VERSION):
            raise ValueError()
        source = receipt["source"]
        ref = GkgBatchRef(source["source_url"], source["source_expected_size_bytes"], source["source_expected_md5"])
        provenance = {"source_url": ref.source_url, "source_expected_size_bytes": str(ref.expected_size_bytes),
                      "source_expected_md5": ref.expected_md5}
        batch_id = f"{stamp}:gkg:english"
        batch_timestamp = ref.timestamp.isoformat().replace("+00:00", "Z")
        if (ref.timestamp.strftime("%Y%m%d%H%M%S") != stamp
                or ref.expected_size_bytes > MAX_ZIP_BYTES
                or source != {**provenance, "source_expected_size_bytes": ref.expected_size_bytes}
                or receipt["batch_id"] != batch_id or receipt["batch_timestamp_utc"] != batch_timestamp):
            raise ValueError()
        if not receipt["completed_at_utc"].endswith("Z"):
            raise ValueError()
        datetime.fromisoformat(receipt["completed_at_utc"].replace("Z", "+00:00"))
        count = receipt["row_count"]
        if (any(type(receipt[k]) is not int for k in ("row_count", "accepted_row_count", "rejected_row_count"))
                or not 0 <= count <= MAX_PHASE1_ROWS
                or receipt["accepted_row_count"] != count or receipt["rejected_row_count"] != 0
                or (expected_row_count is not None and count != expected_row_count)):
            raise ValueError()
        if (receipt["raw"]["uri"] != f"gs://{store.bucket.name}/{raw_name}"
                or receipt["parsed"]["uri"] != f"gs://{store.bucket.name}/{parsed_name}"
                or type(receipt["parsed"]["size_bytes"]) is not int or receipt["parsed"]["size_bytes"] <= 0):
            raise ValueError()
        if count > max_rows or receipt["parsed"]["size_bytes"] > parsed_limit:
            raise PublishError(_budget_message(batch_id, large_replay, "receipt row count or compressed archive size"))
        raw = store.verify_artifact(receipt["raw"])
        raw_sha = receipt["raw"]["sha256"]
        if (raw.metadata != {**provenance, "contract_version": str(CONTRACT_VERSION), "sha256": raw_sha}
                or int(raw.size) != ref.expected_size_bytes
                or raw.md5_hash != base64.b64encode(bytes.fromhex(ref.expected_md5)).decode("ascii")):
            raise ValueError()
        parsed = store.verify_artifact(receipt["parsed"])
        parsed_sha = receipt["parsed"]["sha256"]
        if parsed.metadata != {"contract_version": str(CONTRACT_VERSION), "source_sha256": raw_sha, "sha256": parsed_sha}:
            raise ValueError()
        parsed_path = root / f"{stamp}.jsonl.gz"
        _read_checked(parsed, parsed_path)
    except (TypeError, KeyError, ValueError, AttributeError, RecursionError):
        raise StorageConflict(f"Invalid receipt, lineage or archive bounds for {stamp}:gkg:english") from None

    batch = PublishBatch(batch_id, count, str(receipt_blob.generation), str(parsed.generation), parsed_sha)
    return batch, batch_timestamp, parsed_path, int(parsed.size)


def _budget_message(batch_id, large_replay, limit):
    guidance = ("review the approved large replay budget" if large_replay
                else "use an explicitly approved single-batch large_batch replay")
    return f"Replay limit exceeded for {batch_id} ({limit}); {guidance}"


def _messages(path, batch: PublishBatch, timestamp, columns, max_bytes, large_replay):
    """Yield key and exact Phase 1 JSON bytes; fully exhaust to check count and gzip CRC."""
    count = total = 0
    try:
        with gzip.open(path, "rb") as source:
            while line := source.readline(MAX_MESSAGE_BYTES + 1):
                total += len(line)
                count += 1
                if total > max_bytes:
                    raise PublishError(_budget_message(batch.batch_id, large_replay, "decoded JSONL size"))
                if not line.endswith(b"\n") or count > batch.row_count:
                    raise ValueError()
                value = line[:-1]
                row = _strict_json(value)
                if (set(row) != _ENVELOPE_FIELDS
                        or type(row["contract_version"]) is not int or row["contract_version"] != CONTRACT_VERSION
                        or row["batch_id"] != batch.batch_id or row["batch_timestamp_utc"] != timestamp):
                    raise ValueError()
                source_columns = row["source_columns"]
                if set(source_columns) != columns or any(not isinstance(v, str) for v in source_columns.values()):
                    raise ValueError()
                key = source_columns["gkg_record_id"].encode("utf-8")
                if len(key) + len(value) > MAX_MESSAGE_BYTES:
                    raise ValueError()
                yield key, value
        if count != batch.row_count:
            raise ValueError()
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, OSError, EOFError, zlib.error):
        raise StorageConflict(f"Invalid Phase 1 JSONL, row count or Kafka bounds for {batch.batch_id}") from None


def _new_producer(settings):
    from confluent_kafka import Producer

    return Producer(settings)


def _send(producer, messages, batch: PublishBatch):
    sent = queued_bytes = queued = acknowledged = 0
    delivery_failed = False

    def delivered(error, _message):
        nonlocal acknowledged, delivery_failed
        if error is not None:
            delivery_failed = True
        else:
            acknowledged += 1

    def confirm():
        if producer.flush(FLUSH_TIMEOUT_SECONDS) or delivery_failed or acknowledged != sent:
            raise PublishError("Unconfirmed Kafka delivery")

    for key, value in messages:
        size = len(key) + len(value)
        try:
            if queued == MAX_CHUNK_ROWS or queued_bytes + size > MAX_CHUNK_BYTES:
                confirm()
                queued_bytes = queued = 0
            producer.produce(TOPIC, key=key, value=value, on_delivery=delivered)
        except Exception:
            raise PublishError(f"Unconfirmed Kafka delivery for {batch.batch_id} ({acknowledged}/{batch.row_count} acknowledged)") from None
        queued += 1
        queued_bytes += size
        sent += 1
    try:
        confirm()
    except Exception:
        raise PublishError(f"Unconfirmed Kafka delivery for {batch.batch_id} ({acknowledged}/{batch.row_count} acknowledged)") from None


def publish_archived(client, bucket: str, bootstrap_servers: str, batch_ids: list[str], *,
                     expected_row_count: int | None = None, large_batch: LargeBatchBudget | None = None,
                     producer_factory=None) -> list[PublishBatch]:
    stamps = validate_batch_ids(batch_ids)
    if expected_row_count is not None and len(stamps) != 1:
        raise ValueError("Only a single live batch may specify its materialized row count")
    if large_batch is not None and (len(stamps) != 1 or expected_row_count is not None):
        raise ValueError("The large replay budget is manual-only and requires exactly one batch ID")
    contract = load_contract()
    if contract.version != CONTRACT_VERSION:
        raise ValueError("Unsupported active GDELT archive contract")
    columns = set(contract.columns)
    prepared = []
    if large_batch is None:
        remaining_parsed, remaining_jsonl = MAX_REPLAY_PARSED_BYTES, MAX_REPLAY_JSONL_BYTES
        max_parsed, max_rows = MAX_PARSED_BYTES, MAX_ROWS_PER_BATCH
    else:
        max_parsed = remaining_parsed = large_batch.max_compressed_mib * MIB
        remaining_jsonl = large_batch.max_decoded_mib * MIB
        max_rows = MAX_PHASE1_ROWS
    elevated = large_batch is not None
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        store = ArchiveStore(client, bucket, root)
        # Fail on any missing or malformed batch before creating a producer. A
        # private gzip copy lets us validate the entire replay with bounded RAM.
        for stamp in stamps:
            batch, timestamp, path, size = _prepare_batch(
                store, root, stamp, expected_row_count, min(max_parsed, remaining_parsed), max_rows, elevated)
            remaining_parsed -= size
            consumed = sum(len(value) + 1 for _, value in _messages(path, batch, timestamp, columns, remaining_jsonl, elevated))
            remaining_jsonl -= consumed
            prepared.append((batch, timestamp, path, consumed))

        if any(batch.row_count for batch, _, _, _ in prepared):
            factory = producer_factory or _new_producer
            try:
                producer = factory({
                    "bootstrap.servers": bootstrap_servers,
                    "client.id": "gdelt-phase2-dagster",
                    "acks": "all",
                    "enable.idempotence": True,
                    "allow.auto.create.topics": False,
                    "message.timeout.ms": 30_000,
                    "message.max.bytes": KAFKA_RECORD_LIMIT,
                    "batch.size": KAFKA_RECORD_LIMIT,
                    "queue.buffering.max.messages": MAX_CHUNK_ROWS,
                    "queue.buffering.max.kbytes": 32 * 1024,
                })
            except Exception:
                raise PublishError("Unable to initialize the GDELT Kafka producer") from None
            for batch, timestamp, path, decoded_size in prepared:
                if batch.row_count:
                    _send(producer, _messages(path, batch, timestamp, columns, decoded_size, elevated), batch)
    return [batch for batch, _, _, _ in prepared]
