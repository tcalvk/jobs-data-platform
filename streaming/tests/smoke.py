#!/usr/bin/env python3
"""Black-box Phase 2 smoke against a disposable, private local Compose stack."""

from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shlex
import signal
import stat
import subprocess
import sys
import time
from urllib.parse import unquote, urlsplit
from uuid import uuid4


COMPOSE = Path(__file__).resolve().parents[1] / "compose.yaml"
SERVICES = ("kafka", "topic-init", "jobmanager", "taskmanager")
BROKER = "kafka:9092"
INPUT = "gdelt.articles"
NORMALIZED = "gdelt.articles.normalized"
SILVER = "gdelt.workforce_news"
KAFKA_BIN = "/opt/kafka/bin"
HEADLINE = "Local employers announce new hiring"
UNRELATED_HEADLINE = "Library opens a new reading room"
SOURCE_COLUMNS = """
gkg_record_id date source_collection_identifier source_common_name document_identifier
counts v2_counts themes v2_themes locations v2_locations persons v2_persons organizations
v2_organizations v2_tone dates gcam sharing_image related_images social_image_embeds
social_video_embeds quotations all_names amounts translation_info extras
""".split()


class SmokeFailure(RuntimeError):
    pass


class CommandFailure(SmokeFailure):
    pass


def require(condition, message):
    if not condition:
        raise SmokeFailure(message)


def fixture_batches(now):
    latest = now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0)
    first, second = (latest - timedelta(minutes=n) for n in (30, 15))

    def row(batch, sequence, url, *, record_id=None, classification="v1"):
        stamp = batch.strftime("%Y%m%d%H%M%S")
        fields = dict.fromkeys(SOURCE_COLUMNS, "")
        fields.update(
            gkg_record_id=record_id or f"{stamp}-{sequence}",
            date=stamp,
            source_collection_identifier="1",
            source_common_name="news.example.invalid",
            document_identifier=url,
            themes={"v1": "WB_2670_JOBS;", "v2": "", "other": "TAX_FNCACT;"}[classification],
            v2_themes={"v1": "", "v2": "WB_2670_JOBS,10;", "other": "TAX_FNCACT,10;"}[classification],
            organizations="Example Employers;",
            extras=f"<PAGE_TITLE>{UNRELATED_HEADLINE if classification == 'other' else HEADLINE}</PAGE_TITLE>",
        )
        return {
            "contract_version": 1,
            "batch_id": f"{stamp}:gkg:english",
            "batch_timestamp_utc": batch.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source_columns": fields,
        }

    base = "https://news.example.invalid"
    a = row(first, 1, f"{base}/hiring-a")
    unrelated = row(first, 2, f"{base}/other", classification="other")
    missing_a = row(first, 3, "")

    same_record = row(second, 1, f"{base}/different-url-for-same-id", record_id=input_id(a))
    same_url = row(second, 2, "https://NEWS.example.invalid:443/hiring-a")
    similar_headline = row(second, 3, f"{base}/hiring-b", classification="v2")
    missing_b = row(second, 4, "")
    late_candidate = row(second, 5, f"{base}/other", classification="v2")

    restart_same_record = row(latest, 1, f"{base}/another-url-for-same-id", record_id=input_id(a))
    restart_same_url = row(latest, 2, "https://news.example.invalid:443/hiring-a")
    restart_same_missing = row(latest, 3, "", record_id=input_id(missing_a))
    restart_new = row(latest, 4, f"{base}/new-after-restart")

    return (
        ([a, unrelated, missing_a], [a, missing_a]),
        ([same_record, same_url, similar_headline, missing_b, late_candidate],
         [similar_headline, missing_b, late_candidate]),
        ([restart_same_record, restart_same_url, restart_same_missing, restart_new], [restart_new]),
    )


def input_id(row):
    return row["source_columns"]["gkg_record_id"]


def fixture_counts(rows):
    return Counter((input_id(row), row["batch_id"]) for row in rows)


def positive_seconds(text):
    value = int(text)
    if not 1 <= value <= 600:
        raise ValueError("expected 1 to 600 seconds")
    return value


class Stack:
    services = SERVICES
    def __init__(self, context, phase_timeout):
        self.context = context
        self.phase_timeout = phase_timeout
        self.project = f"gdelt-smoke-{uuid4().hex}"
        # Do not let environment overrides select another Docker endpoint, compose file,
        # profile, .env or production service settings. Inherit only client basics.
        self.env = {name: os.environ[name] for name in (
            "PATH", "HOME", "DOCKER_CONFIG", "XDG_RUNTIME_DIR", "LANG", "LC_ALL", "TMPDIR",
        ) if name in os.environ}
        self.env["FLINK_START_MODE"] = "fresh"
        self.docker = ("docker", "--context", context)
        self.compose_args = (
            "compose", "--file", str(COMPOSE), "--env-file", os.devnull,
            "--project-name", self.project, "--profile", "*",
        )

    def command(self, args, *, timeout=20, data=None, allow_failure=False):
        try:
            result = subprocess.run(
                args, env=self.env, stdin=subprocess.DEVNULL if data is None else None,
                input=data, capture_output=True, text=True, encoding="utf-8", timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            details = ""
            if isinstance(exc, subprocess.TimeoutExpired):
                details = f"\n{exc.stdout or b''!r}\n{exc.stderr or b''!r}"
            raise CommandFailure(f"{shlex.join(args)}: {exc}{details}") from exc
        if result.returncode and not allow_failure:
            raise CommandFailure(f"{shlex.join(args)} exited {result.returncode}\n"
                                 f"{result.stdout.strip()}\n{result.stderr.strip()}")
        return result

    def compose(self, *args, **kwargs):
        return self.command((*self.docker, *self.compose_args, *args), **kwargs)

    def validate_endpoint(self):
        # Context inspection reads local CLI metadata without contacting the daemon.
        contexts = json.loads(self.command(("docker", "context", "inspect", "--", self.context)).stdout)
        endpoint = urlsplit(contexts[0]["Endpoints"]["docker"]["Host"])
        socket = Path(unquote(endpoint.path))
        require(endpoint.scheme == "unix" and not endpoint.netloc and not endpoint.query
                and not endpoint.fragment and socket.is_absolute(),
                "refusing Docker context without a local Unix socket")
        try:
            is_socket = stat.S_ISSOCK(socket.stat().st_mode)
        except OSError:
            is_socket = False
        require(is_socket, f"Docker endpoint is not an accessible local socket: {socket}")

    def preflight(self):
        self.validate_endpoint()
        config = json.loads(self.compose("config", "--format", "json").stdout)
        self.validate_project(config)
        for resource in ("container", "volume", "network"):
            args = [resource, "ls", "-q", "--filter", f"label=com.docker.compose.project={self.project}"]
            if resource == "container":
                args.append("--all")
            require(not self.command((*self.docker, *args)).stdout.strip(),
                    f"generated Compose project already owns {resource} resources")
        # Check names too: Docker can reuse pre-existing volumes without Compose labels.
        for resource in ("volumes", "networks"):
            names = {obj["name"] for obj in config.get(resource, {}).values()}
            if names:
                existing = self.command((*self.docker, resource[:-1], "ls", "--format", "{{.Name}}"))
                require(not names.intersection(existing.stdout.splitlines()),
                        f"generated Compose project would reuse existing {resource}")

    def validate_project(self, config):
        require(config.get("name") == self.project, "Compose project isolation could not be verified")
        services = config.get("services", {})
        require(set(services) == set(self.services), f"expected only these Compose services: {self.services}")
        require(not (config.get("secrets") or config.get("configs")),
                "smoke stack must not consume external config or credentials")
        for section, driver in (("networks", "bridge"), ("volumes", "local")):
            for key, obj in config.get(section, {}).items():
                require(not obj.get("external") and obj.get("name") == f"{self.project}_{key}"
                        and obj.get("driver", driver) == driver and not obj.get("driver_opts"),
                        f"refusing non-project-owned or host-backed Compose {section}: {key}")
                if section == "networks":
                    require(obj.get("internal"), f"refusing Compose network with external routes: {key}")
        forbidden = ("container_name", "ports", "network_mode", "ipc", "pid", "privileged",
                     "volumes_from", "devices", "use_api_socket", "env_file", "extends")
        for name, service in services.items():
            require(not any(service.get(key) for key in forbidden),
                    f"{name}: refusing host access or non-project-scoped resources")
            for mount in service.get("volumes", []):
                source = mount.get("source")
                if mount.get("type") == "bind":
                    require(source and Path(source).resolve().is_relative_to(COMPOSE.parent)
                            and mount.get("read_only") and Path(source).is_file(),
                            f"{name}: only existing read-only file mounts within streaming/ are permitted")
                else:
                    require(mount.get("type") == "volume" and (not source or source in config.get("volumes", {})),
                            f"{name}: refusing non-project-scoped mount")

    def rest(self, path):
        result = self.compose(
            "exec", "-T", "jobmanager", "sh", "-ec",
            'url="http://127.0.0.1:8081$1"; if command -v curl >/dev/null; then '
            'exec curl --noproxy "*" --max-time 5 -fsS "$url"; '
            'else exec wget -T 5 -qO- "$url"; fi', "smoke-rest", path,
        )
        return json.loads(result.stdout)

    def wait(self, description, probe):
        deadline = time.monotonic() + self.phase_timeout
        while True:
            result, observation = probe()
            if result is not None:
                return result
            if time.monotonic() >= deadline:
                raise SmokeFailure(f"timed out: {description}; last observation: {observation}")
            time.sleep(min(1, max(0, deadline - time.monotonic())))

    def running_job(self):
        def probe():
            try:
                jobs = self.rest("/jobs/overview")["jobs"]
            except CommandFailure as exc:
                return None, str(exc)
            require(len(jobs) <= 1, f"expected one Flink application, found: {jobs}")
            if jobs:
                state = jobs[0]["state"]
                require(state not in {"FAILED", "CANCELED", "FINISHED", "SUSPENDED"},
                        f"Flink job reached terminal state {state}")
                if state == "RUNNING":
                    return jobs[0]["jid"], state
            return None, jobs

        return self.wait("Flink application RUNNING", probe)

    def checkpoint(self, job, *, after_output=False):
        path = f"/jobs/{job}/checkpoints"
        floor = -1
        if after_output:
            # A checkpoint already in progress when outputs were read could have
            # taken an earlier snapshot. Wait for a fresh checkpoint instead.
            sample = self.rest(path)
            checkpoints = sample["history"] + list(sample["latest"].values())
            floor = max((cp["id"] for cp in checkpoints if cp), default=-1)

        def probe():
            sample = self.rest(path)
            cp = sample["latest"]["completed"]
            return (cp if cp and cp["id"] > floor else None), sample["counts"]

        return self.wait(f"completed Flink checkpoint > {floor}", probe)

    def publish(self, rows):
        # Use the publisher's actual record-ID key. The local topic has one
        # partition and sync send waits for acknowledgment of each fixture.
        payload = "".join(f"{input_id(row)}\t{json.dumps(row, separators=(',', ':'))}\n" for row in rows)
        sent = self.kafka_cli(
            "kafka-console-producer.sh",
            "--bootstrap-server", BROKER, "--topic", INPUT, "--sync",
            "--property", "parse.key=true", "--producer-property", "acks=all",
            "--producer-property", "request.timeout.ms=5000",
            "--producer-property", "delivery.timeout.ms=15000", data=payload, timeout=30,
        )
        require("ERROR" not in sent.stderr, f"Kafka producer failed: {sent.stderr}")
        print(f"Published {len(rows)} rows from {rows[0]['batch_id']}", flush=True)

    def kafka_cli(self, script, *args, **kwargs):
        return self.compose("exec", "-T", "-e", "KAFKA_HEAP_OPTS=-Xms32m -Xmx96m",
                            "kafka", f"{KAFKA_BIN}/{script}", *args, **kwargs)

    def snapshot(self, topic):
        result = self.kafka_cli(
            "kafka-console-consumer.sh",
            "--bootstrap-server", BROKER, "--topic", topic, "--from-beginning",
            "--timeout-ms", "5000", "--consumer-property", "enable.auto.commit=false",
            "--consumer-property", "isolation.level=read_committed", allow_failure=True,
        )
        # The console tool exits on inactivity; Kafka versions may report that
        # intentional timeout on stderr as an Error/TimeoutException.
        processed = re.search(r"Processed a total of (\d+) messages", result.stderr)
        idle_exit = bool(processed and "org.apache.kafka.common.errors.TimeoutException" in result.stderr)
        require(not result.returncode or idle_exit,
                f"Kafka snapshot of {topic} failed ({result.returncode}): {result.stderr}")
        require(idle_exit or "ERROR" not in result.stderr, f"Kafka snapshot of {topic} failed: {result.stderr}")
        try:
            rows = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
            require(processed and int(processed[1]) == len(rows),
                    f"Kafka snapshot of {topic} incomplete: {result.stderr}")
            require(all(isinstance(row["record_id"], str) and row["record_id"] for row in rows),
                    f"{topic} produced an empty or non-string record_id")
            for row in rows:
                document = row["document_identifier"]
                # Only a host case/default-port variant is present in the fixtures.
                expected_url = document.replace("NEWS.", "news.").replace(":443/", "/") if document else None
                expected_headline = self.headlines[(row["record_id"], row["batch_id"])]
                require(row["canonical_url"] == expected_url and row["headline"] == expected_headline
                        and row["organizations"] == ["Example Employers"],
                        f"{topic} produced malformed normalization: {row}")
            return Counter((row["record_id"], row["batch_id"]) for row in rows)
        except (ValueError, KeyError, TypeError) as exc:
            raise SmokeFailure(f"invalid JSON output on {topic}: {result.stdout[:2000]}") from exc

    def outputs(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            normalized = pool.submit(self.snapshot, NORMALIZED)
            silver = pool.submit(self.snapshot, SILVER)
            return normalized.result(), silver.result()

    def check_outputs(self, phase, job, normalized, silver, *, recovered=False):
        def probe():
            norm_out, silver_out = self.outputs()
            # Before failure we expect one normalized result per delivered fixture;
            # during recovery, tolerate at-least-once redelivery in normalized.
            unexpected = (set(norm_out) - set(normalized)) if recovered else (norm_out - normalized)
            require(not unexpected, f"{phase}: unexpected normalized output: {unexpected}")
            extra = (set(silver_out) - set(silver)) if recovered else (silver_out - silver)
            require(not extra, f"{phase}: unexpected workforce rows: {extra}")
            missing = (normalized - norm_out, silver - silver_out)
            return (True if not any(missing) else None), f"missing normalized={missing[0]}, workforce={missing[1]}"

        self.wait(f"{phase} outputs", probe)
        cp = self.checkpoint(job, after_output=True)
        # Negative assertions follow a fresh checkpoint to catch writes buffered
        # on the independent sink branches when the expected records first arrived.
        norm_out, silver_out = self.outputs()
        if recovered:
            require(set(silver_out) == set(silver) and not (silver - silver_out),
                    f"{phase}: workforce expected at least {silver}, found {silver_out}")
            require(set(norm_out) == set(normalized) and not (normalized - norm_out),
                    f"{phase}: normalized expected at least {normalized}, found {norm_out}")
        else:
            require(silver_out == silver, f"{phase}: workforce expected {silver}, found {silver_out}")
            require(norm_out == normalized, f"{phase}: normalized expected {normalized}, found {norm_out}")
        print(f"{phase}: normalized={sum(norm_out.values())}, workforce={sum(silver_out.values())}; "
              f"completed checkpoint={cp['id']}", flush=True)
        return cp

    def restart_worker(self, job, saved, queued_rows):
        path = f"/jobs/{job}/checkpoints"
        previous = self.rest(path)["latest"]["restored"]
        # Zero grace forces the worker down without restarting Kafka or the JobManager.
        self.compose("stop", "--timeout", "0", "taskmanager")

        def deregistered():
            managers = self.rest("/taskmanagers")["taskmanagers"]
            return (True if not managers else None), managers

        self.wait("stopped TaskManager to disappear from Flink", deregistered)
        self.publish(queued_rows)  # Kafka must retain input published during the worker outage.
        self.compose("start", "taskmanager")

        def restored():
            cp = self.rest(path)["latest"]["restored"]
            state = self.rest(f"/jobs/{job}")["state"]
            ok = cp and cp != previous and cp["id"] >= saved["id"] and state == "RUNNING"
            return (cp if ok else None), f"state={state}, latest restored={cp}, required checkpoint >= {saved['id']}"

        cp = self.wait("Flink to restore the same job from a verified checkpoint", restored)
        print(f"Restored task execution from checkpoint={cp['id']} (job {job})", flush=True)

    def exercise(self):
        (first, first_silver), (second, second_silver), (later, later_silver) = fixture_batches(datetime.now(timezone.utc))
        self.headlines = {
            (input_id(row), row["batch_id"]): row["source_columns"]["extras"].removeprefix("<PAGE_TITLE>").removesuffix("</PAGE_TITLE>")
            for row in first + second + later
        }
        job = self.running_job()
        self.checkpoint(job)
        require(self.outputs() == (Counter(), Counter()), "new smoke output topics are not empty")

        self.publish(first)
        norm, silver = fixture_counts(first), fixture_counts(first_silver)
        self.check_outputs("first batch", job, norm, silver)
        self.publish(second)
        norm += fixture_counts(second)
        silver += fixture_counts(second_silver)
        self.check_outputs("second batch", job, norm, silver)

        self.publish(first)  # Explicitly bounded replay: exactly one earlier batch.
        norm += fixture_counts(first)
        saved = self.check_outputs("bounded replay", job, norm, silver)

        self.restart_worker(job, saved, later)
        norm += fixture_counts(later)
        silver += fixture_counts(later_silver)
        self.check_outputs("post-restart batch", job, norm, silver, recovered=True)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--local", required=True, action="store_true",
                        help="confirm the selected Docker context is local, with no remote socket proxy")
    parser.add_argument("--context", required=True, help="explicit local Docker context name")
    parser.add_argument("--phase-timeout", type=positive_seconds, default=180, metavar="SECONDS",
                        help="bounded wait for each checkpoint/recovery/output phase (default: 180)")
    args = parser.parse_args()

    def interrupted(signum, _frame):
        raise KeyboardInterrupt(f"received signal {signum}")

    signal.signal(signal.SIGTERM, interrupted)
    stack = Stack(args.context, args.phase_timeout)
    cleanup = False
    status = 0
    try:
        stack.preflight()
        print(f"Starting disposable project {stack.project} in context {args.context}", flush=True)
        cleanup = True  # Also clean up a partially started project.
        stack.compose("up", "--detach", "--build", *SERVICES, timeout=600)
        stack.exercise()
    except (SmokeFailure, KeyboardInterrupt, ValueError, KeyError) as exc:
        print(f"SMOKE FAILED: {exc}", file=sys.stderr)
        status = 1
        if cleanup:
            for diagnostic in [("ps", "--all"), ("logs", "--no-color", "--tail", "45", *SERVICES)]:
                try:
                    result = stack.compose(*diagnostic, allow_failure=True)
                    print((result.stdout + result.stderr).strip(), file=sys.stderr)
                except CommandFailure as diagnostic_error:
                    print(diagnostic_error, file=sys.stderr)
    finally:
        if cleanup:
            down = (*stack.docker, *stack.compose_args, "down", "--volumes", "--timeout", "5")
            try:
                stack.command(down, timeout=60)
            except (CommandFailure, KeyboardInterrupt) as exc:
                print(f"Cleanup failed: {exc}\nRetry only this project: {shlex.join(down)}", file=sys.stderr)
                status = 1
    if not status:
        print("PASS: fixture batches, bounded replay and checkpoint recovery (not an exactly-once test).")
    return status


if __name__ == "__main__":
    sys.exit(main())
