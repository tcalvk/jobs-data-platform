"""Offline checks for latest-only GDELT discovery and queue configuration."""

import io
from pathlib import Path
import unittest
from unittest.mock import Mock, call, patch

from dagster import DefaultSensorStatus, build_sensor_context, validate_run_config
import yaml

from jobs_orchestrator.assets.gdelt_gkg.download import DownloadFailure, _retry
from jobs_orchestrator.assets.gdelt_gkg.manifest import LATEST_URL
from jobs_orchestrator.assets.gdelt_gkg.sensor import gdelt_gkg_latest_sensor
from jobs_orchestrator.definitions import defs


FIRST = "20261024020000"
NEXT = "20261024021500"
AFTER_DOWNTIME = "20261024050000"
ARCHIVE = "data.gdeltproject.org/gdeltv2/{}.gkg.csv.zip"
MD5 = "F0123456789ABCDEF0123456789ABCDE"
OPEN = "jobs_orchestrator.assets.gdelt_gkg.sample._open"


def manifest(stamp, size=42):
    return io.BytesIO(f"{size} {MD5} http://{ARCHIVE.format(stamp)}\n".encode())


class GdeltSensorTests(unittest.TestCase):
    def test_stopped_registration_first_tick_and_valid_run_config(self):
        sensor = gdelt_gkg_latest_sensor
        self.assertIn(sensor, defs.sensors)
        self.assertEqual(sensor.default_status, DefaultSensorStatus.STOPPED)
        self.assertEqual(sensor.minimum_interval_seconds, 300)
        self.assertEqual(sensor.job_name, "gdelt_gkg_ingest_job")
        with patch(OPEN, side_effect=[manifest(FIRST), manifest(FIRST)]) as opened:
            tick = sensor.evaluate_tick(build_sensor_context())
            independent_tick = sensor.evaluate_tick(build_sensor_context())
        self.assertEqual(opened.call_args_list, [call(LATEST_URL)] * 2)
        (request,) = tick.run_requests
        self.assertEqual(request.run_key, "2026-10-24T02:00:00+00:00")
        self.assertEqual(request.run_key, independent_tick.run_requests[0].run_key)
        self.assertEqual(tick.cursor, request.run_key)
        job = defs.resolve_job_def(sensor.job_name)
        config = validate_run_config(job, request.run_config)
        self.assertEqual(config["ops"]["gdelt_gkg_ingest"]["config"]["pinned_batch"], {
            "source_url": f"https://{ARCHIVE.format(FIRST)}",
            "expected_size_bytes": 42,
            "expected_md5": MD5.lower(),
        })

    def test_repeat_changed_same_timestamp_and_rollback_do_not_queue(self):
        with patch(OPEN, side_effect=[manifest(NEXT), manifest(NEXT, size=43), manifest(FIRST)]) as opened:
            tick = gdelt_gkg_latest_sensor.evaluate_tick(build_sensor_context())
            for _ in range(2):
                skipped = gdelt_gkg_latest_sensor.evaluate_tick(build_sensor_context(cursor=tick.cursor))
                self.assertFalse(skipped.run_requests)
                self.assertIn("not newer", skipped.skip_message)
                self.assertEqual(skipped.cursor, tick.cursor)
        self.assertEqual(opened.call_args_list, [call(LATEST_URL)] * 3)

    def test_downtime_skips_missed_intervals_without_lookup(self):
        with patch(OPEN, side_effect=[manifest(FIRST), manifest(AFTER_DOWNTIME)]) as opened:
            first = gdelt_gkg_latest_sensor.evaluate_tick(build_sensor_context())
            later = gdelt_gkg_latest_sensor.evaluate_tick(build_sensor_context(cursor=first.cursor))
        self.assertEqual(opened.call_args_list, [call(LATEST_URL)] * 2)
        (request,) = later.run_requests
        self.assertEqual(request.run_key, "2026-10-24T05:00:00+00:00")
        self.assertEqual(later.cursor, request.run_key)

    def test_fetch_failures_are_visible_and_do_not_advance_cursor(self):
        with patch(OPEN, return_value=manifest(FIRST)):
            first = gdelt_gkg_latest_sensor.evaluate_tick(build_sensor_context())

        context = build_sensor_context(cursor=first.cursor)
        sleep = Mock()
        with (patch(OPEN, side_effect=TimeoutError) as opened,
              patch("jobs_orchestrator.assets.gdelt_gkg.download._retry", side_effect=lambda op: _retry(op, sleep=sleep)),
              self.assertRaisesRegex(DownloadFailure, "three attempts")):
            gdelt_gkg_latest_sensor.evaluate_tick(context)
        self.assertEqual(opened.call_args_list, [call(LATEST_URL)] * 3)
        self.assertEqual(sleep.call_args_list, [call(1), call(2)])
        self.assertEqual(context.cursor, first.cursor)

        with patch(OPEN, return_value=io.BytesIO(b"no GKG row")), self.assertRaises(ValueError):
            gdelt_gkg_latest_sensor.evaluate_tick(context)
        self.assertEqual(context.cursor, first.cursor)

        with patch(OPEN, return_value=manifest(NEXT)):
            recovered = gdelt_gkg_latest_sensor.evaluate_tick(context)
        self.assertEqual(len(recovered.run_requests), 1)

    def test_queue_template_serializes_ingest_job_runs(self):
        config_path = Path(__file__).resolve().parents[1] / "deploy" / "dagster.yaml.example"
        coordinator = yaml.safe_load(config_path.read_text())["run_coordinator"]
        self.assertEqual(coordinator["class"], "QueuedRunCoordinator")
        limits = coordinator["config"]["tag_concurrency_limits"]
        ingest = defs.resolve_job_def("gdelt_gkg_ingest_job")
        self.assertEqual(ingest.run_tags["workload"], "gdelt_gkg_ingest")
        self.assertIn({"key": "workload", "value": ingest.run_tags["workload"], "limit": 1}, limits)
        self.assertIn({"key": "workload", "value": "serpapi_load_jobs", "limit": 1}, limits)
        self.assertNotIn("workload", defs.resolve_job_def("gdelt_gkg_sample_job").run_tags)
