"""Offline Phase 1 archive → Dagster → Kafka tests with real landing bytes."""

import gzip
import hashlib
import json
import unittest
from unittest.mock import Mock, PropertyMock, patch

from dagster import AssetMaterialization, DagsterInstance, DefaultSensorStatus, Failure, build_sensor_context

from jobs_orchestrator.assets.gdelt_gkg.contract import load_contract
from jobs_orchestrator.assets.gdelt_gkg.manifest import GkgBatchRef
from jobs_orchestrator.assets.gdelt_gkg.pipeline import ingest_one_batch
from jobs_orchestrator.assets.gdelt_gkg.publish_job import PAGE_SIZE, PHASE1_ASSET, gdelt_kafka_live_sensor
from jobs_orchestrator.assets.gdelt_gkg.publisher import (
    KAFKA_RECORD_LIMIT,
    MIB,
    LargeBatchBudget,
    PublishError,
    publish_archived,
)
from jobs_orchestrator.assets.gdelt_gkg.storage import StorageConflict
from jobs_orchestrator.definitions import defs
from jobs_orchestrator.resources.gdelt_storage import GdeltStorageResource

from test_gdelt_ingest import FakeStorage, PARSED, RAW, RECEIPT, STAMP, archive


FIRST = STAMP + ":gkg:english"
NEXT = "20261024021500:gkg:english"
FIRST_FIELDS = ["20261024020000-123", "20261024020000", "1", "example.test", "https://example.test/café"] + [""] * 22
RECORD = ("\t".join(FIRST_FIELDS) + "\n").encode("utf-8")
PILOT_ENV = {
    "GDELT_KAFKA_PUBLISH_ENABLED": "true",
    "GDELT_KAFKA_ARCHIVE_BUCKET": FakeStorage.name,
    "GDELT_KAFKA_BOOTSTRAP_SERVERS": "kafka:9092",
    "GDELT_KAFKA_START_AFTER_STORAGE_ID": "0",
}
def batch_input(batch_id=FIRST, rows=RECORD):
    stamp = batch_id.partition(":")[0]
    data = archive(rows, f"{stamp}.gkg.csv")
    return data, GkgBatchRef(f"https://data.gdeltproject.org/gdeltv2/{stamp}.gkg.csv.zip", len(data), hashlib.md5(data).hexdigest())


def ingest_fixture(storage, batch_id=FIRST, rows=RECORD):
    data, ref = batch_input(batch_id, rows)
    with patch("jobs_orchestrator.assets.gdelt_gkg.pipeline.download_archive", side_effect=lambda _, path: path.write_bytes(data)):
        ingest_one_batch(ref, load_contract(), storage)


class FakeProducer:
    def __init__(self, failure=None):
        self.messages, self.callbacks = [], []
        self.failure = failure

    def produce(self, topic, *, key, value, on_delivery):
        if self.failure == "produce":
            raise BufferError("synthetic full buffer")
        self.messages.append((topic, key, value))
        self.callbacks.append(on_delivery)

    def flush(self, timeout):
        assert 0 < timeout <= 35
        if self.failure == "pending":
            return len(self.callbacks)
        for index, callback in enumerate(self.callbacks):
            if self.failure != "missing_callback":
                callback("synthetic Kafka error" if self.failure == "nack" and index else None, None)
        self.callbacks.clear()
        return 0


class ReceiptPublisherTests(unittest.TestCase):
    def setUp(self):
        self.storage = FakeStorage()

    def publish(self, *batch_ids, **kwargs):
        return publish_archived(self.storage, self.storage.name, "kafka:9092", list(batch_ids), **kwargs)

    def assert_no_publish(self, *batch_ids, **kwargs):
        factory = Mock(side_effect=AssertionError("Kafka must receive zero messages"))
        with self.assertRaises(StorageConflict):
            self.publish(*batch_ids, producer_factory=factory, **kwargs)
        factory.assert_not_called()

    def rewrite(self, name, payload, *, checksum=True, generation_offset=0):
        _, metadata, generation = self.storage.objects[name]
        if checksum:
            metadata = {**metadata, "sha256": hashlib.sha256(payload).hexdigest()}
        self.storage.objects[name] = (payload, metadata, generation + generation_offset)

    def edit_receipt(self, edit):
        value = json.loads(self.storage.objects[RECEIPT][0])
        edit(value)
        self.rewrite(RECEIPT, json.dumps(value).encode("utf-8"))

    def replace_parsed_bytes_and_receipt(self, payload):
        self.rewrite(PARSED, payload)
        self.edit_receipt(lambda receipt: receipt["parsed"].update(size_bytes=len(payload), sha256=hashlib.sha256(payload).hexdigest()))

    def test_reads_only_exact_receipt_and_parsed_payload_for_requested_batches(self):
        ingest_fixture(self.storage)
        ingest_fixture(self.storage, NEXT)
        self.storage.downloads.clear()
        producer = FakeProducer()
        factory = Mock(return_value=producer)
        with patch.object(self.storage, "list_blobs", side_effect=AssertionError("must not discover")):
            (result,) = self.publish(FIRST, producer_factory=factory)

        self.assertEqual(self.storage.downloads, [RECEIPT, PARSED])
        self.assertEqual(result.batch_id, FIRST)
        self.assertEqual(result.row_count, 1)
        self.assertEqual(result.receipt_generation, str(self.storage.objects[RECEIPT][2]))
        self.assertEqual(result.parsed_generation, str(self.storage.objects[PARSED][2]))
        self.assertEqual(result.parsed_sha256, self.storage.objects[PARSED][1]["sha256"])
        self.assertEqual(producer.messages, [("gdelt.articles", FIRST_FIELDS[0].encode(), gzip.decompress(self.storage.objects[PARSED][0])[:-1])])
        self.assertEqual(json.loads(producer.messages[0][2])["source_columns"]["document_identifier"], FIRST_FIELDS[4])
        settings = factory.call_args.args[0]
        self.assertEqual(settings["acks"], "all")
        self.assertTrue(settings["enable.idempotence"])
        self.assertFalse(settings["allow.auto.create.topics"])
        self.assertEqual(settings["message.max.bytes"], 16 * 1024 * 1024)

    def test_empty_committed_batch_succeeds_without_broker(self):
        ingest_fixture(self.storage, rows=b"")
        factory = Mock(side_effect=AssertionError("No broker requests for empty receipt"))
        (result,) = self.publish(FIRST, producer_factory=factory, expected_row_count=0)
        self.assertEqual(result.row_count, 0)
        factory.assert_not_called()

    def test_missing_and_invalid_receipt_releases_no_messages_even_in_multi_batch(self):
        ingest_fixture(self.storage)
        self.assert_no_publish(FIRST, NEXT)
        self.rewrite(RECEIPT, b"{}", checksum=False)
        self.assert_no_publish(FIRST)
        self.rewrite(RECEIPT, b"{}")
        self.assert_no_publish(FIRST)
        del self.storage.objects[RECEIPT]
        self.assert_no_publish(FIRST)

    def test_artifact_generation_sha_raw_lineage_and_live_count(self):
        for field in ("generation", "checksum", "raw", "live count", "wrong path", "count type"):
            with self.subTest(field=field):
                self.storage = FakeStorage()
                ingest_fixture(self.storage)
                if field == "generation":
                    self.rewrite(PARSED, self.storage.objects[PARSED][0], generation_offset=1)
                elif field == "checksum":
                    payload = self.storage.objects[PARSED][0]
                    self.rewrite(PARSED, payload[:-1] + bytes([payload[-1] ^ 1]), checksum=False)
                elif field == "raw":
                    del self.storage.objects[RAW]
                elif field == "wrong path":
                    self.edit_receipt(lambda receipt: receipt["parsed"].update(uri="gs://elsewhere/batch"))
                elif field == "count type":
                    self.edit_receipt(lambda receipt: receipt.update(row_count=True))
                self.assert_no_publish(FIRST, expected_row_count=2 if field == "live count" else None)

    def test_fully_validates_gzip_row_count_and_later_rows_before_sending_first_row(self):
        for field in ("late row", "count", "late CRC", "duplicate key"):
            with self.subTest(field=field):
                self.storage = FakeStorage()
                ingest_fixture(self.storage, rows=RECORD * 2)
                plain = gzip.decompress(self.storage.objects[PARSED][0])
                first, second = plain.splitlines(keepends=True)
                if field == "late row":
                    replacement = gzip.compress(first + second.replace(b"gkg:english", b"gkg:translated"))
                elif field == "count":
                    replacement = gzip.compress(first)
                elif field == "late CRC":
                    replacement = self.storage.objects[PARSED][0][:-1]
                else:
                    replacement = gzip.compress(first + second.replace(b'"contract_version":1', b'"contract_version":1,"contract_version":1'))
                self.replace_parsed_bytes_and_receipt(replacement)
                self.assert_no_publish(FIRST)

    def test_large_escaped_phase1_message_fits_pilot_kafka_limit(self):
        fields = FIRST_FIELDS[:]
        fields[-1] = "\x01" * (1800 * 1024)
        ingest_fixture(self.storage, rows=("\t".join(fields) + "\n").encode())
        producer = FakeProducer()
        self.publish(FIRST, producer_factory=Mock(return_value=producer))
        (topic, key, value), = producer.messages
        self.assertEqual(topic, "gdelt.articles")
        self.assertGreater(len(value), 10 * 1024 * 1024)
        self.assertLess(len(value) + len(key), KAFKA_RECORD_LIMIT)

    def test_pilot_replay_limits_and_exact_unique_batch_ids(self):
        ingest_fixture(self.storage)
        factory = Mock()
        for ids in ([], ["latest"], [FIRST, FIRST], ["20261024020300:gkg:english"], [FIRST] * 6):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                self.publish(*ids, producer_factory=factory)
        factory.assert_not_called()
        ingest_fixture(self.storage, NEXT)
        # Exceeding the standard aggregate replay budget fails before producer
        # creation and points at the manual-only large replay path.
        for name, size in (
            ("MAX_REPLAY_PARSED_BYTES", len(self.storage.objects[PARSED][0])),
            ("MAX_REPLAY_JSONL_BYTES", len(gzip.decompress(self.storage.objects[PARSED][0]))),
        ):
            with self.subTest(limit=name), patch(f"jobs_orchestrator.assets.gdelt_gkg.publisher.{name}", size):
                with self.assertRaisesRegex(PublishError, "large_batch replay"):
                    self.publish(FIRST, NEXT, producer_factory=factory)
        factory.assert_not_called()

    def test_phase1_row_count_above_standard_cap_is_recoverable_with_explicit_large_budget(self):
        # Phase 1 has no row-count cap below its 250 MiB source cap. A 100,001-row
        # committed batch (the reproduced QA case) must not be permanently
        # unpublishable just because the standard replay budget is 100,000 rows.
        rows = ("\t".join(FIRST_FIELDS) + "\n").encode() * 100_001
        ingest_fixture(self.storage, rows=rows)
        factory = Mock(side_effect=AssertionError("standard replay must not send"))
        with self.assertRaisesRegex(PublishError, "large_batch replay"):
            self.publish(FIRST, producer_factory=factory)
        factory.assert_not_called()

        parsed_size = len(self.storage.objects[PARSED][0])
        decoded_size = len(gzip.decompress(self.storage.objects[PARSED][0]))
        budget = LargeBatchBudget(-(-parsed_size // MIB), -(-decoded_size // MIB))
        producer = FakeProducer()
        (result,) = self.publish(FIRST, producer_factory=Mock(return_value=producer), large_batch=budget)
        self.assertEqual(result.row_count, 100_001)
        self.assertEqual(len(producer.messages), 100_001)

    def test_large_budget_is_single_manual_batch_only(self):
        ingest_fixture(self.storage)
        factory = Mock()
        budget = LargeBatchBudget(1, 1)
        cases = (
            {"batch_ids": [FIRST, FIRST], "large_batch": budget},
            {"batch_ids": [FIRST], "expected_row_count": 1, "large_batch": budget},
        )
        for kwargs in cases:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                ids = kwargs.pop("batch_ids")
                publish_archived(self.storage, self.storage.name, "kafka:9092", ids, **kwargs,
                                 producer_factory=factory)
        for invalid in ((0, 1), (1, 0), (12 * 1024 + 1, 1), (1, 12 * 1024 + 1), (True, 1)):
            with self.subTest(budget=invalid), self.assertRaises(ValueError):
                LargeBatchBudget(*invalid)
        factory.assert_not_called()

    def test_delivery_error_timeout_missing_report_and_enqueue_failure_cannot_report_success(self):
        ingest_fixture(self.storage, rows=RECORD * 2)
        for failure in ("nack", "pending", "missing_callback", "produce"):
            with self.subTest(failure=failure), self.assertRaisesRegex(PublishError, "Unconfirmed Kafka delivery"):
                self.publish(FIRST, producer_factory=Mock(return_value=FakeProducer(failure)))


class PublishDagsterTests(unittest.TestCase):
    def evaluate(self, instance, cursor=None):
        return gdelt_kafka_live_sensor.evaluate_tick(build_sensor_context(instance=instance, cursor=cursor))

    def test_exact_replay_after_delivery_failure_without_live_sensor(self):
        storage = FakeStorage()
        ingest_fixture(storage, rows=RECORD * 2)
        failed_producer, replay_producer = FakeProducer("nack"), FakeProducer()
        replay = defs.resolve_job_def("gdelt_kafka_replay_job")
        config = {"ops": {"gdelt_kafka_publish_replay": {"config": {"batch_ids": [FIRST]}}}}
        with (
            DagsterInstance.ephemeral() as instance,
            patch.dict("os.environ", PILOT_ENV),
            patch.object(GdeltStorageResource, "storage_client", new_callable=PropertyMock, return_value=storage),
            patch.object(storage, "list_blobs", side_effect=AssertionError("must not discover")),
            patch("jobs_orchestrator.assets.gdelt_gkg.publisher._new_producer",
                  side_effect=[failed_producer, replay_producer]),
        ):
            self.assertFalse(replay.execute_in_process(instance=instance, run_config=config, raise_on_error=False).success)
            self.assertTrue(replay.execute_in_process(instance=instance, run_config=config).success)
        self.assertEqual(len(failed_producer.messages), 2)
        self.assertEqual(failed_producer.messages, replay_producer.messages)

    def test_env_backed_ingest_records_resolved_bucket(self):
        storage = FakeStorage()
        data, ref = batch_input()
        config = {"ops": {"gdelt_gkg_ingest": {"config": {
            "bucket": {"env": "PBP547_TEST_BUCKET"},
            "pinned_batch": {"source_url": ref.source_url, "expected_size_bytes": ref.expected_size_bytes,
                             "expected_md5": ref.expected_md5},
        }}}}
        with (
            DagsterInstance.ephemeral() as instance,
            patch.dict("os.environ", {"PBP547_TEST_BUCKET": storage.name}),
            patch.object(GdeltStorageResource, "storage_client", new_callable=PropertyMock, return_value=storage),
            patch("jobs_orchestrator.assets.gdelt_gkg.pipeline.download_archive",
                  side_effect=lambda _, path: path.write_bytes(data)),
        ):
            result = defs.resolve_job_def("gdelt_gkg_ingest_job").execute_in_process(instance=instance, run_config=config)
        self.assertTrue(result.success)
        self.assertEqual(result.asset_materializations_for_node("gdelt_gkg_ingest")[0].metadata["archive_bucket"].value, storage.name)

    def test_guard_off_does_not_advance_sensor_or_access_storage_even_on_manual_run(self):
        self.assertIs(gdelt_kafka_live_sensor.default_status, DefaultSensorStatus.STOPPED)
        with (
            patch.dict("os.environ", {"GDELT_KAFKA_PUBLISH_ENABLED": "false"}),
            patch.object(GdeltStorageResource, "storage_client", new_callable=PropertyMock) as client,
            patch("jobs_orchestrator.assets.gdelt_gkg.publisher._new_producer") as producer,
        ):
            sensor = gdelt_kafka_live_sensor.evaluate_tick(build_sensor_context(cursor="42"))
            self.assertFalse(sensor.run_requests)
            self.assertEqual(sensor.cursor, "42")
            replay = defs.resolve_job_def("gdelt_kafka_replay_job").execute_in_process(
                run_config={"ops": {"gdelt_kafka_publish_replay": {"config": {"batch_ids": [FIRST]}}}},
                raise_on_error=False,
            )
            self.assertFalse(replay.success)
            live = defs.resolve_job_def("gdelt_kafka_live_job").execute_in_process(
                run_config={"ops": {"gdelt_kafka_publish_live": {"config": {"phase1_storage_id": 42}}}},
                raise_on_error=False,
            )
            self.assertFalse(live.success)
        client.assert_not_called()
        producer.assert_not_called()

    def test_requires_explicit_cutover_until_durable_cursor_exists(self):
        with DagsterInstance.ephemeral() as instance, patch.dict("os.environ", {**PILOT_ENV, "GDELT_KAFKA_START_AFTER_STORAGE_ID": ""}):
            with self.assertRaisesRegex(Exception, "GDELT_KAFKA_START_AFTER_STORAGE_ID"):
                self.evaluate(instance)
            self.assertEqual(self.evaluate(instance, "10").cursor, "10")

    def test_nonzero_initial_cutover_must_be_an_actual_phase1_event(self):
        with DagsterInstance.ephemeral() as instance:
            for _ in range(2):
                instance.report_runless_asset_event(AssetMaterialization(PHASE1_ASSET, metadata={"status": "complete"}))
            first, second = instance.fetch_materializations(PHASE1_ASSET, limit=2, ascending=True).records
            with patch.dict("os.environ", {**PILOT_ENV, "GDELT_KAFKA_START_AFTER_STORAGE_ID": str(second.storage_id + 1)}):
                with self.assertRaisesRegex(Exception, "must point to a retained Phase 1 materialization"):
                    self.evaluate(instance)
            with patch.dict("os.environ", {**PILOT_ENV, "GDELT_KAFKA_START_AFTER_STORAGE_ID": str(first.storage_id)}):
                tick = self.evaluate(instance)
                (request,) = tick.run_requests
                self.assertEqual(request.run_key, f"phase1-materialization:{second.storage_id}")

    def test_sensor_pages_ordered_materialization_ids_without_skipping_successes(self):
        with DagsterInstance.ephemeral() as instance, patch.dict("os.environ", PILOT_ENV):
            statuses = ["rejected"] * (PAGE_SIZE + 1) + ["complete", "already_complete", "unknown"]
            for status in statuses:
                instance.report_runless_asset_event(AssetMaterialization(PHASE1_ASSET, metadata={"status": status}))
            records = instance.fetch_materializations(PHASE1_ASSET, limit=99, ascending=True).records
            ids = [r.storage_id for r in records]
            rejected = self.evaluate(instance)
            self.assertEqual(rejected.cursor, str(ids[PAGE_SIZE - 1]))
            self.assertFalse(rejected.run_requests)
            cursor = rejected.cursor
            for event_id in ids[-3:]:
                tick = self.evaluate(instance, cursor)
                (request,) = tick.run_requests
                self.assertEqual(request.run_key, f"phase1-materialization:{event_id}")
                self.assertEqual(self.evaluate(instance, cursor).run_requests, tick.run_requests)
                self.assertEqual(tick.cursor, str(event_id))
                cursor = tick.cursor
            self.assertFalse(self.evaluate(instance, cursor).run_requests)

    def test_real_already_complete_materialization_failure_and_independent_exact_replay(self):
        storage = FakeStorage()
        data, ref = batch_input(rows=RECORD * 2)
        source = defs.resolve_job_def("gdelt_gkg_ingest_job")
        live = defs.resolve_job_def("gdelt_kafka_live_job")
        replay = defs.resolve_job_def("gdelt_kafka_replay_job")
        ingest_config = {"ops": {"gdelt_gkg_ingest": {"config": {"pinned_batch": {
            "source_url": ref.source_url, "expected_size_bytes": ref.expected_size_bytes, "expected_md5": ref.expected_md5,
        }}}}}
        replay_config = {"ops": {"gdelt_kafka_publish_replay": {"config": {"batch_ids": [FIRST]}}}}
        failed_producer = FakeProducer("nack")
        replay_producer = FakeProducer()
        with (
            DagsterInstance.local_temp(overrides={"telemetry": {"enabled": False}}) as instance,
            patch.dict("os.environ", PILOT_ENV),
            patch.object(GdeltStorageResource, "storage_client", new_callable=PropertyMock, return_value=storage),
            patch("jobs_orchestrator.assets.gdelt_gkg.pipeline.download_archive", side_effect=lambda _, path: path.write_bytes(data)) as gdelt_download,
            patch("jobs_orchestrator.assets.gdelt_gkg.publisher._new_producer", side_effect=[failed_producer, replay_producer]),
        ):
            self.assertTrue(source.execute_in_process(instance=instance, run_config=ingest_config).success)
            cursor = self.evaluate(instance).cursor
            second = source.execute_in_process(instance=instance, run_config=ingest_config)
            self.assertEqual(second.asset_materializations_for_node("gdelt_gkg_ingest")[0].metadata["status"].value, "already_complete")
            tick = self.evaluate(instance, cursor)
            (request,) = tick.run_requests
            result = live.execute_in_process(instance=instance, run_config=request.run_config, tags=request.tags, raise_on_error=False)
            self.assertFalse(result.success)
            self.assertEqual(len(failed_producer.messages), 2)
            self.assertFalse(self.evaluate(instance, tick.cursor).run_requests)
            with patch.object(storage, "list_blobs", side_effect=AssertionError("must not discover")):
                self.assertTrue(replay.execute_in_process(instance=instance, run_config=replay_config).success)
            self.assertEqual(failed_producer.messages, replay_producer.messages)
            gdelt_download.assert_called_once()


    def test_env_backed_ingest_bucket_override_records_identity_and_publishes(self):
        # A valid Phase 1 run may supply its bucket via Dagster env config. The
        # resolved identity must be recorded at ingest instead of re-resolving
        # today's environment when the live publisher runs later.
        storage = FakeStorage()
        data, ref = batch_input()
        source = defs.resolve_job_def("gdelt_gkg_ingest_job")
        live = defs.resolve_job_def("gdelt_kafka_live_job")
        ingest_config = {"ops": {"gdelt_gkg_ingest": {"config": {
            "bucket": {"env": "PBP547_TEST_BUCKET"},
            "pinned_batch": {
                "source_url": ref.source_url,
                "expected_size_bytes": ref.expected_size_bytes,
                "expected_md5": ref.expected_md5,
            },
        }}}}
        producer = FakeProducer()
        with (
            DagsterInstance.ephemeral() as instance,
            patch.dict("os.environ", {**PILOT_ENV, "PBP547_TEST_BUCKET": storage.name}),
            patch.object(GdeltStorageResource, "storage_client", new_callable=PropertyMock, return_value=storage),
            patch("jobs_orchestrator.assets.gdelt_gkg.pipeline.download_archive",
                  side_effect=lambda _, path: path.write_bytes(data)),
            patch("jobs_orchestrator.assets.gdelt_gkg.publisher._new_producer", return_value=producer),
        ):
            ingested = source.execute_in_process(instance=instance, run_config=ingest_config)
            self.assertTrue(ingested.success)
            metadata = ingested.asset_materializations_for_node("gdelt_gkg_ingest")[0].metadata
            self.assertEqual(metadata["archive_bucket"].value, storage.name)
            (request,) = self.evaluate(instance).run_requests
            published = live.execute_in_process(
                instance=instance, run_config=request.run_config, tags=request.tags
            )
            self.assertTrue(published.success)
            self.assertEqual([message[0] for message in producer.messages], ["gdelt.articles"])

    def test_legacy_materialization_without_recorded_bucket_fails_closed(self):
        with DagsterInstance.ephemeral() as instance, patch.dict("os.environ", PILOT_ENV):
            instance.report_runless_asset_event(AssetMaterialization(PHASE1_ASSET, metadata={
                "status": "complete", "batch_id": FIRST, "contract_version": 1, "row_count": 1,
            }))
            (request,) = self.evaluate(instance).run_requests
            with (
                patch.object(GdeltStorageResource, "storage_client", new_callable=PropertyMock) as client,
                patch("jobs_orchestrator.assets.gdelt_gkg.publisher._new_producer") as producer,
            ):
                result = defs.resolve_job_def("gdelt_kafka_live_job").execute_in_process(
                    instance=instance, run_config=request.run_config, tags=request.tags, raise_on_error=False
                )
            self.assertFalse(result.success)
            client.assert_not_called()
            producer.assert_not_called()


if __name__ == "__main__":
    unittest.main()
