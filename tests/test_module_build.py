"""What the image build accepts from a module's own repository."""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import module_build

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = """from app.core.module_types import ModuleSpec

MODULE = ModuleSpec(
    id="guest",
    version="1",
    title_en="Guest",
    title_ru="Guest",
    router="app.modules.guest.router:router",
)
"""
ROUTER = "from fastapi import APIRouter\n\nrouter = APIRouter()\n"


class VerifyTests(unittest.TestCase):
    """Runs the check the way the image build does, on a copy of the application."""

    @classmethod
    def setUpClass(cls):
        cls.project = Path(tempfile.mkdtemp())
        cls.addClassCleanup(shutil.rmtree, cls.project)
        # Without the markers: modules this image was itself built with are not under test.
        ignored = shutil.ignore_patterns("__pycache__", "tests", module_build.EXTERNAL_MARKER)
        for name in ("app", "scripts", "static"):
            shutil.copytree(ROOT / name, cls.project / name, ignore=ignored)

    def verify(self, router: str) -> subprocess.CompletedProcess:
        module = self.project / "app/modules/guest"
        module.mkdir(exist_ok=True)
        (module / "__init__.py").touch()
        (module / "module.py").write_text(MANIFEST)
        (module / "router.py").write_text(router)
        (module / module_build.EXTERNAL_MARKER).write_text("https://a.example/b/guest\n")
        return subprocess.run(
            [sys.executable, "scripts/module_build.py", "verify"],
            cwd=self.project,
            env={
                "PATH": "/usr/bin:/bin",
                "NETSANCTUM_LOAD_DOTENV": "0",
                "PYTHONDONTWRITEBYTECODE": "1",
                "INSTALLED_MODULES": "guest,vault",
            },
            capture_output=True,
            text=True,
        )

    def test_a_sound_module_passes(self):
        result = self.verify(ROUTER)

        self.assertEqual(0, result.returncode, result.stderr)

    def test_code_behind_the_manifest_has_to_load(self):
        for router in ("router = (\n", "import no_such_library\n", "other = 1\n"):
            with self.subTest(router=router):
                result = self.verify(router)

                self.assertNotEqual(0, result.returncode)
                self.assertIn("guest: app.modules.guest.router:router", result.stderr)

    def test_another_module_is_out_of_reach(self):
        for line in (
            "def late():\n    from app.modules.vault import models\n",
            "QUERY = 'SELECT * FROM vault_items'\n",
        ):
            with self.subTest(line=line):
                result = self.verify(ROUTER + line)

                self.assertNotEqual(0, result.returncode)
                self.assertIn("uses vault directly", result.stderr)


@unittest.skipUnless(shutil.which("git"), "fetches a git repository")
class FetchTests(unittest.TestCase):
    def test_the_fetched_commit_is_recorded(self):
        with tempfile.TemporaryDirectory() as temporary:
            repository, target = Path(temporary) / "guest", Path(temporary) / "target"
            repository.mkdir()
            (repository / "__init__.py").touch()
            (repository / "module.py").write_text(MANIFEST)
            git = ["git", "-C", str(repository), "-c", "user.name=t", "-c", "user.email=t@example.com"]
            subprocess.run([*git, "init", "--quiet"], check=True)
            subprocess.run([*git, "add", "."], check=True)
            subprocess.run([*git, "commit", "--quiet", "--no-gpg-sign", "-m", "first"], check=True)
            head = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()

            with patch.object(module_build, "is_repository", return_value=True):
                module_build.fetch_modules(str(repository), target)

            marker = target / "modules/guest" / module_build.EXTERNAL_MARKER
            self.assertEqual(f"{repository}\n{head}\n", marker.read_text())


if __name__ == "__main__":
    unittest.main()
