"""The masonry placement is a pure function in static/vault-grid.js; run it in Node."""

import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
SCRIPT = ROOT / "static" / "vault-grid.js"
NODE = shutil.which("node")


def place(heights, wide, columns, row_height=8, gap=12):
    code = (
        "const {vaultPlaceCards} = require(process.argv[1]);"
        "const a = JSON.parse(process.argv[2]);"
        "console.log(JSON.stringify(vaultPlaceCards(a.h, a.w, a.c, a.rh, a.g)));"
    )
    args = json.dumps({"h": heights, "w": wide, "c": columns, "rh": row_height, "g": gap})
    out = subprocess.run([NODE, "-e", code, str(SCRIPT), args], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


@unittest.skipUnless(NODE, "node is not installed")
class GridPlacementTests(unittest.TestCase):
    def test_a_single_column_stacks_in_order(self):
        placed = place([100, 100, 100], [False] * 3, 1)
        rows = [p["row"] for p in placed]
        self.assertEqual(sorted(rows), rows)
        self.assertTrue(all(p["column"] == 1 for p in placed))

    def test_the_next_card_goes_under_the_shortest_column(self):
        # Heights 300 / 60 / 60: the third card must sit under the short second one.
        placed = place([300, 60, 60], [False] * 3, 2)
        self.assertEqual([1, 2, 2], [p["column"] for p in placed])
        self.assertGreater(placed[2]["row"], placed[1]["row"])

    def test_no_two_cards_overlap(self):
        heights = [90, 240, 130, 60, 310, 75, 180, 120, 95]
        wide = [False, True, False, False, True, False, False, True, False]
        for columns in (1, 2, 3, 4):
            cells = set()
            for p in place(heights, wide, columns):
                for column in range(p["column"], p["column"] + p["width"]):
                    for row in range(p["row"], p["row"] + p["rows"]):
                        self.assertNotIn((column, row), cells, columns)
                        cells.add((column, row))
                self.assertLessEqual(p["column"] + p["width"] - 1, columns)

    def test_a_wide_card_gets_one_column_when_there_is_only_one(self):
        self.assertEqual(1, place([100], [True], 1)[0]["width"])

    def test_a_wide_card_sits_on_the_lowest_pair(self):
        placed = place([400, 40, 40, 100], [False, False, False, True], 3)
        self.assertEqual(2, placed[3]["column"])


class GridScriptIsLoadedTests(unittest.TestCase):
    def test_the_dashboard_loads_the_script_before_its_own(self):
        template = (Path(__file__).resolve().parents[1] / "templates" / "vault_dashboard.html").read_text()
        self.assertLess(template.index("/static/vault-grid.js"), template.index("function vaultLayoutGrid()"))


if __name__ == "__main__":
    unittest.main()
