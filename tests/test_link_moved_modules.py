"""start.sh gives an installation from before the split its modules' addresses."""

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

START = Path(__file__).resolve().parents[1] / "start.sh"
REPOSITORY = "https://github.com/YatsenkoYura/netsanctum-{}.git"


@unittest.skipUnless(shutil.which("bash") and shutil.which("awk"), "runs part of start.sh")
class LinkMovedModulesTests(unittest.TestCase):
    def link(self, env: str) -> dict[str, str]:
        script = START.read_text()
        functions = "".join(
            re.search(rf"(?ms)^{name}\(\) \{{\n.*?^\}}\n", script)[0]
            for name in ("env_get", "env_set", "link_moved_modules")
        )
        with tempfile.TemporaryDirectory() as folder:
            env_file = Path(folder) / ".env"
            env_file.write_text(env)
            subprocess.run(
                ["bash", "-euc", f'ENV_FILE="$1"\n{functions}\nlink_moved_modules', "bash", str(env_file)],
                check=True,
                capture_output=True,
            )
            return dict(line.split("=", 1) for line in env_file.read_text().splitlines() if "=" in line)

    def addresses(self, *names: str) -> str:
        return ",".join(REPOSITORY.format(name) for name in names)

    def test_default_installation_keeps_what_default_included(self):
        env = self.link("NETSANCTUM_MODULES=default\nNETSANCTUM_EXTERNAL_MODULES=\nENABLED_MODULES=\n")

        self.assertEqual(
            self.addresses("alllib", "computercraft", "tabletop-games", "video-archiver", "youtube"),
            env["NETSANCTUM_EXTERNAL_MODULES"],
        )
        self.assertEqual("1", env["NETSANCTUM_MOVED_MODULES_LINKED"])

    def test_explicit_selection_links_only_what_it_named(self):
        env = self.link("NETSANCTUM_MODULES=vault, mail,youtube\nNETSANCTUM_EXTERNAL_MODULES=mine\n")

        self.assertEqual("mine," + self.addresses("mail", "youtube"), env["NETSANCTUM_EXTERNAL_MODULES"])

    def test_it_happens_once(self):
        env = self.link("NETSANCTUM_MOVED_MODULES_LINKED=1\nNETSANCTUM_EXTERNAL_MODULES=\n")

        self.assertEqual("", env["NETSANCTUM_EXTERNAL_MODULES"])


if __name__ == "__main__":
    unittest.main()
