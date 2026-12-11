"""The request the application writes, and the script that acts on it."""

import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app.core import builder

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/builder.sh"
# Records what it was asked to do; fails the step named in FAIL_ON.
FAKE_DOCKER = """#!/bin/sh
echo "$* [${NETSANCTUM_EXTERNAL_MODULES:-}]" >> "$CALLS"
case "$*" in
    "compose ps -q web") echo web-container ;;
    *".Config.Image"*) echo app-image ;;
    *".Image}}"*) echo sha256:running ;;
    *"$FAIL_ON"*) exit 1 ;;
esac
"""


class BuilderRequestTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        (self.root / "heartbeat").write_text(str(int(time.time())))
        environment = {"BUILDER_REQUESTS_DIR": str(self.root), "BUILDER_STATUS_DIR": str(self.root)}
        patcher = patch.dict(os.environ, environment)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_request_lists_the_repositories(self):
        request_id = builder.request([builder.repository("https://example.com/me/mod.git", "v1")])

        self.assertEqual(
            f"id={request_id}\nmodule=https://example.com/me/mod.git#v1\n",
            (self.root / "request").read_text(),
        )
        self.assertTrue(builder.busy())
        with self.assertRaises(builder.BuilderError):
            builder.request([])

    def test_only_plain_https_addresses_are_accepted(self):
        for url in (
            "http://example.com/a/b",
            "https://token@example.com/a/b",
            "https://example.com/a/b$(id)",
            "https://example.com/a b",
            "https://example.com/a,https://example.com/c",
            "file:///etc",
        ):
            with self.subTest(url=url), self.assertRaises(builder.BuilderError):
                builder.repository(url)

    def test_nothing_is_asked_of_a_builder_that_is_not_there(self):
        (self.root / "heartbeat").write_text("0")

        with self.assertRaises(builder.BuilderError) as refused:
            builder.request([])

        self.assertEqual("unavailable", refused.exception.code)


@unittest.skipUnless(shutil.which("awk") and shutil.which("paste"), "runs the builder script")
class BuilderScriptTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        for name in ("requests", "status", "bin", "project"):
            (self.root / name).mkdir()
        docker = self.root / "bin/docker"
        docker.write_text(FAKE_DOCKER)
        docker.chmod(0o755)
        self.env_file = self.root / "project/.env"
        self.env_file.write_text("A=1\nNETSANCTUM_EXTERNAL_MODULES=mine,https://old.example/x/y\nB=2\n")

    def run_request(self, *lines, fail_on="never"):
        (self.root / "requests/request").write_text("".join(f"{line}\n" for line in lines))
        process = subprocess.Popen(
            ["sh", str(SCRIPT)],
            cwd=self.root / "project",
            env={
                "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}",
                "BUILDER_REQUESTS": str(self.root / "requests"),
                "BUILDER_STATUS": str(self.root / "status"),
                "CALLS": str(self.root / "calls"),
                "FAIL_ON": fail_on,
            },
            start_new_session=True,
        )
        try:
            for _ in range(100):
                state = self.root / "status/state"
                if state.is_file() and ("=done" in state.read_text() or "=failed" in state.read_text()):
                    break
                time.sleep(0.1)
        finally:
            os.killpg(process.pid, 9)
            process.wait()
        calls = self.root / "calls"
        return (self.root / "status/state").read_text(), calls.read_text() if calls.is_file() else ""

    def test_a_good_build_is_started_and_recorded(self):
        state, calls = self.run_request("id=" + "a" * 16, "module=https://example.com/me/mod#v1")

        self.assertIn("phase=done", state)
        self.assertIn("compose build web [https://example.com/me/mod#v1,mine]", calls)
        self.assertIn("image tag sha256:running app-image:previous ", calls)
        self.assertIn("compose up -d --no-deps --force-recreate --wait", calls)
        env = self.env_file.read_text()
        self.assertIn("A=1\nNETSANCTUM_EXTERNAL_MODULES=https://example.com/me/mod#v1,mine\nB=2\n", env)

    def test_a_failed_step_changes_nothing(self):
        before = self.env_file.read_text()
        for fail_on, restores in (("compose build", False), ("compose run", True), ("--wait", True)):
            with self.subTest(fail_on=fail_on):
                for leftover in ("status/state", "status/last_id", "calls"):
                    (self.root / leftover).unlink(missing_ok=True)
                state, calls = self.run_request(
                    "id=" + "b" * 16, "module=https://a.example/b/c", fail_on=fail_on
                )

                self.assertIn("phase=failed", state)
                self.assertEqual(restores, "image tag app-image:previous app-image " in calls)
                self.assertEqual(before, self.env_file.read_text())

    def test_a_request_cannot_carry_anything_else(self):
        for line in ("module=https://a.example/b$(touch pwned)", "NETSANCTUM_MODULES=core", "module=--help"):
            with self.subTest(line=line):
                (self.root / "status/last_id").unlink(missing_ok=True)
                (self.root / "status/state").unlink(missing_ok=True)

                state, calls = self.run_request("id=" + "c" * 16, line)

                self.assertIn("error=request", state)
                self.assertEqual("", calls)
        self.assertFalse((self.root / "project/pwned").exists())


if __name__ == "__main__":
    unittest.main()
