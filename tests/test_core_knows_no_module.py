"""The core serves modules without knowing which ones exist."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# "search", "storage" and "sharing" are ordinary words, or modules the core requires.
NAMES = ("alllib", "computercraft", "mail", "music", "planner", "tabletop", "video_archiver", "youtube")
SERVICE_WORDS = re.compile(rf"(?<![a-z])({'|'.join(NAMES)})(?![a-z])", re.IGNORECASE)
COMMENT = re.compile(r"^\s*(#|//|/\*|\*|<!--|\{#)")


def core_files():
    yield ROOT / "app/main.py"
    for path in sorted((ROOT / "app/core").rglob("*")):
        if path.suffix in {".py", ".html"}:
            yield path


class CoreIndependenceTests(unittest.TestCase):
    def test_core_code_names_no_module(self):
        found = [
            f"{path.relative_to(ROOT)}:{number}: {line.strip()[:100]}"
            for path in core_files()
            for number, line in enumerate(path.read_text().splitlines(), 1)
            if SERVICE_WORDS.search(line) and not COMMENT.match(line)
        ]
        self.assertEqual([], found, "declare it in the module's manifest or panel instead")

    def test_core_imports_no_shared_library(self):
        found = [
            str(path.relative_to(ROOT))
            for path in core_files()
            if re.search(r"^\s*(from|import) app\.lib\b", path.read_text(), re.MULTILINE)
        ]
        self.assertEqual([], found)


if __name__ == "__main__":
    unittest.main()
