"""Offline safety checks for the current *manual* JobManager recovery guard.

These tests simulate mounts and Flink's entrypoint; they do not test Flink recovery.
"""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "docker/flink-entrypoint.sh"


class EntrypointGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.state = self.root / "state"
        (self.state / "checkpoints").mkdir(parents=True)
        (self.state / "savepoints").mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name, body in {
            "mountpoint": "exit 0",
            "sync": "exit 0",
            "gosu": 'shift; exec "$@"',
            "flink-entrypoint": 'printf "%s\\n" "$@"',
        }.items():
            f = self.bin / name
            f.write_text("#!/bin/sh\n" + body + "\n")
            f.chmod(0o755)
        # The image has GNU realpath, while the developer host may be macOS.
        realpath = self.bin / "realpath"
        realpath.write_text('#!/usr/bin/env python3\nimport os, sys\n'
                            'p = sys.argv[-1]\n'
                            'sys.exit(1) if not os.path.exists(p) else print(os.path.realpath(p))\n')
        realpath.chmod(0o755)
        source = SCRIPT.read_text().replace('/var/lib/gdelt-launch-attempted', str(self.root / 'stamp'))
        source = source.replace('sync /var/lib', f'sync {self.root}')
        source = source.replace('/opt/flink/pilot-state', str(self.state))
        source = source.replace('/docker-entrypoint.sh', str(self.bin / 'flink-entrypoint'))
        self.script = self.root / "entrypoint.sh"
        self.script.write_text(source)

    def launch(self, mode, restore=""):
        env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}",
               "FLINK_START_MODE": mode, "FLINK_RESTORE_PATH": restore}
        return subprocess.run(["sh", str(self.script), "standalone-job"], env=env,
                              text=True, capture_output=True, check=False)

    def recreate(self):
        (self.root / "stamp").rmdir()

    def test_fresh_is_one_shot_and_cannot_reinitialize_volume(self):
        self.assertEqual(self.launch("fresh").returncode, 0)
        second = self.launch("fresh")
        self.assertNotEqual(second.returncode, 0)
        self.assertIn("one-shot launch", second.stderr)
        self.recreate()
        self.assertNotEqual(self.launch("fresh").returncode, 0)

    def test_restore_requires_explicit_existing_metadata_and_passes_it_through(self):
        path = self.state / "checkpoints" / "job" / "chk-2"
        path.mkdir(parents=True)
        uri = "file://" + str(path)
        self.assertNotEqual(self.launch("restore", uri).returncode, 0)
        self.recreate()
        (path / "_metadata").write_bytes(b"fixture, not real Flink metadata")
        restored = self.launch("restore", uri)
        self.assertEqual(restored.returncode, 0, restored.stderr)
        self.assertIn("--fromSavepoint\n" + uri, restored.stdout)

    def test_restore_rejects_traversal_and_symlink(self):
        target = self.state / "checkpoints" / "job" / "chk-1"
        target.mkdir(parents=True)
        (target / "_metadata").write_bytes(b"x")
        link = self.state / "checkpoints" / "alias"
        link.symlink_to(target, target_is_directory=True)
        for path in (link, self.state / "checkpoints" / "job" / ".." / "job" / "chk-1"):
            result = self.launch("restore", "file://" + str(path))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("canonical", result.stderr)
            self.recreate()


if __name__ == "__main__":
    unittest.main()
