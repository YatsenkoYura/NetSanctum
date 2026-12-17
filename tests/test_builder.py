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
# Records what it was asked to do; fails the step named in FAIL_ON. The SQL it is given
# is recorded as well, and a copy of the database exists from CREATE to the rename.
FAKE_DOCKER = """#!/bin/sh
echo "$* [${NETSANCTUM_EXTERNAL_MODULES:-}]" >> "$CALLS"
case "$*" in
    *"$FAIL_ON"*) exit 1 ;;
    "compose exec"*)
        sql="$(cat)"
        echo "sql: $sql" >> "$CALLS"
        case "$sql" in
            *"SELECT 1 FROM"*) [ ! -f "$CALLS.copy" ] || echo 1 ;;
            *"CREATE DATABASE"*) touch "$CALLS.copy" ;;
            *RENAME*|*"DROP DATABASE"*) rm -f "$CALLS.copy" ;;
        esac ;;
    "compose ps -q web") echo web-container ;;
    *".Config.Image"*) echo app-image ;;
    *".Image}}"*) echo sha256:running ;;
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


class InstalledModulesTests(unittest.TestCase):
    def test_the_commit_is_read_when_the_image_recorded_one(self):
        with tempfile.TemporaryDirectory() as temporary:
            for name, text in (
                ("new", "https://a.example/b/c#v1\nabc123\n"),
                ("old", "https://a.example/d/e\n"),
            ):
                (Path(temporary) / name).mkdir()
                (Path(temporary) / name / builder.MARKER).write_text(text)
            with patch.object(builder, "MODULES_DIR", Path(temporary)):
                new, old = builder.installed()
                self.assertEqual(["https://a.example/b/c#v1", "https://a.example/d/e"], builder.current())

        self.assertEqual(("https://a.example/b/c", "v1", "abc123"), (new["url"], new["ref"], new["commit"]))
        self.assertEqual("", old["commit"])


def pkt(text: str) -> bytes:
    data = text.encode()
    return f"{len(data) + 4:04x}".encode() + data


HEAD = "a" * 40
MAIN = HEAD
DEV = "b" * 40
TAG = "c" * 40
PEELED = "d" * 40
ADVERTISEMENT = (
    pkt("# service=git-upload-pack\n")
    + b"0000"
    + pkt(f"{HEAD} HEAD\0multi_ack symref=HEAD:refs/heads/main agent=git/x\n")
    + pkt(f"{DEV} refs/heads/dev\n")
    + pkt(f"{MAIN} refs/heads/main\n")
    + pkt(f"{TAG} refs/tags/v1\n")
    + pkt(f"{PEELED} refs/tags/v1^{{}}\n")
    + pkt(f"{DEV} refs/tags/dev-only-tag\n")
    + b"0000"
)


class UpdateCheckTests(unittest.TestCase):
    def test_refs_resolve_the_way_a_fetch_would(self):
        refs = builder._advertised_refs(ADVERTISEMENT)

        self.assertEqual(HEAD, builder._resolve(refs, ""))
        self.assertEqual(DEV, builder._resolve(refs, "dev"))
        self.assertEqual(PEELED, builder._resolve(refs, "v1"))
        self.assertIsNone(builder._resolve(refs, "missing"))
        self.assertEqual({}, builder._advertised_refs(b"<html>not git</html>"))

    def test_latest_commit_asks_the_repository_and_refuses_what_is_not_git(self):
        with patch(
            "app.core.remote_fetch.fetch_bytes_checked", return_value=(ADVERTISEMENT, "", "")
        ) as fetch:
            self.assertEqual(DEV, builder.latest_commit("https://example.com/me/mod.git", "dev"))
        self.assertEqual(
            "https://example.com/me/mod.git/info/refs?service=git-upload-pack", fetch.call_args.args[0]
        )
        self.assertEqual((builder.GIT_ADVERTISEMENT,), fetch.call_args.kwargs["allowed_content_prefixes"])

        with patch("app.core.remote_fetch.fetch_bytes_checked") as fetch:
            self.assertEqual(TAG, builder.latest_commit("https://example.com/me/mod.git", TAG))
        fetch.assert_not_called()

        with (
            patch("app.core.remote_fetch.fetch_bytes_checked", return_value=(ADVERTISEMENT, "", "")),
            self.assertRaises(builder.BuilderError) as missing,
        ):
            builder.latest_commit("https://example.com/me/mod.git", "gone")
        self.assertEqual(("check", "gone"), (missing.exception.code, missing.exception.detail))

        for url in ("http://example.com/a/b", "https://user@example.com/a/b"):
            with self.subTest(url=url), self.assertRaises(builder.BuilderError):
                builder.latest_commit(url)

    def test_each_module_is_compared_with_the_commit_it_was_built_from(self):
        from app.core.remote_fetch import RemoteFetchError

        modules = [
            {"id": "current", "url": "https://h.example/o/current", "ref": "", "commit": HEAD},
            {"id": "behind", "url": "https://h.example/o/behind", "ref": "dev", "commit": HEAD},
            {"id": "old_image", "url": "https://h.example/o/old", "ref": "", "commit": ""},
            {"id": "pinned", "url": "https://h.example/o/pinned", "ref": TAG, "commit": TAG},
            {"id": "offline", "url": "https://h.example/o/offline", "ref": "", "commit": HEAD},
        ]

        def fetch(url, **kwargs):
            if "offline" in url:
                raise RemoteFetchError("Remote request failed: timeout")
            return ADVERTISEMENT, "", ""

        with (
            patch.object(builder, "installed", return_value=modules),
            patch("app.core.remote_fetch.fetch_bytes_checked", side_effect=fetch) as fetched,
        ):
            updates = builder.check_updates()

        self.assertEqual(
            {
                "current": "current",
                "behind": "available",
                "old_image": "available",
                "pinned": "pinned",
                "offline": "unknown",
            },
            {module_id: update["state"] for module_id, update in updates.items()},
        )
        self.assertEqual(DEV, updates["behind"]["latest"])
        self.assertIn("timeout", updates["offline"]["error"])
        self.assertEqual(4, fetched.call_count)
        with patch.object(builder, "installed", return_value=[]):
            self.assertEqual({}, builder.check_updates())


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

    def run_request(self, *lines, fail_on="never", browser="1"):
        if lines:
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
                "BUILDER_RESTORE_TRIES": "1",
                "BROWSER_RUNTIME_ENABLED": browser,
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
        steps = (
            "DROP DATABASE IF EXISTS",
            "compose build web",
            "compose stop worker",
            "compose stop web",
            "CREATE DATABASE",
            "compose run --rm --name netsanctum-builder-migrate --no-deps -T migrate",
            "--wait --wait-timeout 180 web",
            "--wait --wait-timeout 180 worker",
            "--wait --wait-timeout 180 browser-proxy",
        )
        self.assertEqual(sorted(map(calls.index, steps)), list(map(calls.index, steps)))
        self.assertNotIn("RENAME", calls)
        self.assertFalse((self.root / "status/rollback").exists())
        env = self.env_file.read_text()
        self.assertIn("A=1\nNETSANCTUM_EXTERNAL_MODULES=https://example.com/me/mod#v1,mine\nB=2\n", env)

    def test_the_proxy_is_left_alone_without_the_browser_runtime(self):
        state, calls = self.run_request("id=" + "a" * 16, "module=https://a.example/b/c", browser="0")

        self.assertIn("phase=done", state)
        self.assertNotIn("browser-proxy", calls)

    def forget(self):
        for leftover in ("status/state", "status/last_id", "status/rollback", "calls", "calls.copy"):
            (self.root / leftover).unlink(missing_ok=True)

    def test_a_failed_step_brings_back_the_image_and_the_database(self):
        before = self.env_file.read_text()
        for fail_on, error, stopped, copied in (
            ("compose build", "build", False, False),
            ("compose stop web", "database copy", True, False),
            ("compose run", "migration", True, True),
            ("180 web", "start", True, True),
            ("180 worker", "start", True, True),
            ("180 browser-proxy", "start", True, True),
        ):
            with self.subTest(fail_on=fail_on):
                self.forget()
                state, calls = self.run_request(
                    "id=" + "b" * 16, "module=https://a.example/b/c", fail_on=fail_on
                )

                self.assertIn(f"phase=failed\nerror={error}\n", state)
                self.assertEqual(stopped, "image tag app-image:previous app-image " in calls)
                self.assertEqual(
                    stopped, "compose up -d --no-deps --force-recreate web worker browser-proxy" in calls
                )
                self.assertEqual(copied, 'ALTER DATABASE :"copy" RENAME TO :"db"' in calls)
                self.assertFalse((self.root / "status/rollback").exists())
                self.assertEqual(before, self.env_file.read_text())

    def test_an_interrupted_update_is_undone_when_the_builder_returns(self):
        (self.root / "status/state").write_text("id=" + "d" * 16 + "\nphase=migrating\nerror=\n")
        (self.root / "status/rollback").write_text("app-image\ninterrupted\n")
        (self.root / "calls.copy").touch()

        state, calls = self.run_request()

        self.assertIn("phase=failed\nerror=interrupted\n", state)
        self.assertLess(calls.index("rm -f netsanctum-builder-migrate"), calls.index("RENAME"))
        self.assertIn('ALTER DATABASE :"copy" RENAME TO :"db"', calls)
        self.assertIn("compose up -d --no-deps --force-recreate web worker browser-proxy", calls)
        self.assertFalse((self.root / "status/rollback").exists())

    def test_a_way_back_that_fails_is_kept_for_another_try(self):
        (self.root / "status/state").write_text("id=" + "e" * 16 + "\nphase=restarting\nerror=\n")
        (self.root / "status/rollback").write_text("app-image\nstart\n")

        # A new request waits: building would drop the copy the way back needs.
        state, calls = self.run_request(
            "id=" + "f" * 16, "module=https://a.example/b/c", fail_on="compose exec"
        )

        self.assertIn("error=start; the previous version is not restored yet", state)
        self.assertNotIn("compose build", calls)
        self.assertTrue((self.root / "status/rollback").is_file())

    def test_a_request_cannot_carry_anything_else(self):
        for line in ("module=https://a.example/b$(touch pwned)", "NETSANCTUM_MODULES=core", "module=--help"):
            with self.subTest(line=line):
                self.forget()

                state, calls = self.run_request("id=" + "c" * 16, line)

                self.assertIn("error=request", state)
                self.assertEqual("", calls)
        self.assertFalse((self.root / "project/pwned").exists())


if __name__ == "__main__":
    unittest.main()
