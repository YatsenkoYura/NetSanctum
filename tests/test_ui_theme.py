import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.core import ui_theme
from app.core.ui_theme import DEFAULT_THEME, THEMES, current_theme, save_theme, theme_context

ROOT = Path(__file__).resolve().parents[1]
THEMES_DIR = ROOT / "static/themes"
VARIABLE = re.compile(r"(--ns-[a-z0-9-]+)\s*:")


def declared_variables(css: str) -> set[str]:
    return set(VARIABLE.findall(css))


class ThemeChoiceTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.path = Path(self._dir.name) / "config" / "ui-theme.json"
        self._patch = patch.object(
            ui_theme, "get_settings", return_value=SimpleNamespace(UI_THEME_FILE=str(self.path))
        )
        self._patch.start()
        ui_theme._cache = None

    def tearDown(self):
        self._patch.stop()
        self._dir.cleanup()
        ui_theme._cache = None

    def test_default_when_nothing_was_chosen(self):
        self.assertEqual(DEFAULT_THEME, current_theme())

    def test_choice_round_trips_and_creates_the_directory(self):
        save_theme("calm")
        self.assertEqual("calm", current_theme())
        save_theme("brutal")
        self.assertEqual("brutal", current_theme())

    def test_unknown_theme_is_refused_and_nothing_is_written(self):
        with self.assertRaises(ValueError):
            save_theme("../../etc")
        self.assertFalse(self.path.exists())

    def test_damaged_or_stale_file_falls_back_to_default(self):
        self.path.parent.mkdir(parents=True)
        for content in ("not json", '["calm"]', '{"theme": "retired-theme"}'):
            with self.subTest(content=content):
                self.path.write_text(content)
                ui_theme._cache = None
                self.assertEqual(DEFAULT_THEME, current_theme())

    def test_context_offers_the_choice_and_the_catalogue(self):
        save_theme("calm")
        context = theme_context(None)
        self.assertEqual("calm", context["ui_theme"])
        self.assertEqual(THEMES, context["ui_themes"])


class ThemeStylesheetContractTests(unittest.TestCase):
    def test_default_theme_is_the_original_brutal_look(self):
        self.assertEqual("brutal", DEFAULT_THEME)
        self.assertEqual("brutal", THEMES[0].id)
        brutal = (THEMES_DIR / "brutal.css").read_text()
        # On :root, so a page that names no theme still gets the default.
        self.assertRegex(brutal, r":root,\s*\[data-theme=\"brutal\"\]")

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_brutal_palette_is_exactly_tailwinds(self):
        # The default theme must render what the raw classes rendered before
        # themes existed; drift here is a visible regression for every page.
        if subprocess.run(["node", "--version"], capture_output=True).returncode != 0:
            self.skipTest("node is not installed")
        probe = subprocess.run(
            [
                "node",
                "-e",
                "const c=require('tailwindcss/colors');"
                "for (const n of ['zinc','teal']) for (const [k,v] of Object.entries(c[n])) console.log(n+'-'+k, v);",
            ],
            capture_output=True,
            text=True,
            cwd=ROOT,
        )
        if probe.returncode != 0:
            self.skipTest("tailwindcss is not installed (npm ci)")
        brutal = (THEMES_DIR / "brutal.css").read_text()
        for line in probe.stdout.split("\n"):
            if not line:
                continue
            name, value = line.split()
            channels = " ".join(str(int(value[i : i + 2], 16)) for i in (1, 3, 5))
            self.assertIn(f"--ns-{name}: {channels};", brutal, name)

    def test_every_theme_has_a_file_that_assigns_every_variable(self):
        required = declared_variables((THEMES_DIR / "brutal.css").read_text())
        self.assertGreater(len(required), 30)
        for theme in THEMES:
            with self.subTest(theme=theme.id):
                css = (THEMES_DIR / f"{theme.id}.css").read_text()
                self.assertIn(f'[data-theme="{theme.id}"]', css)
                self.assertEqual(set(), required - declared_variables(css))

    def test_every_theme_is_compiled_into_the_stylesheet(self):
        source = (ROOT / "static/tailwind.input.css").read_text()
        compiled = (ROOT / "static/tailwind.css").read_text()
        for theme in THEMES:
            with self.subTest(theme=theme.id):
                self.assertIn(f'@import "./themes/{theme.id}.css";', source)
                self.assertIn(f"[data-theme={theme.id}]", compiled)
        # Utilities read the theme instead of fixed values.
        self.assertIn("rgb(var(--ns-zinc-900)/var(--tw-bg-opacity,1))", compiled)
        self.assertIn(".uppercase{text-transform:var(--ns-uppercase)}", compiled)

    def test_every_full_page_names_the_theme(self):
        for template in (
            "app/core/templates/base.html",
            "app/modules/system/sharing/templates/shared_base.html",
            "app/modules/tabletop_games/templates/tabletop_join.html",
            "app/modules/tabletop_games/templates/tabletop_player.html",
        ):
            if not (ROOT / template).is_file():
                continue  # a module kept in its own repository
            with self.subTest(template=template):
                self.assertIn(
                    "data-theme=\"{{ ui_theme|default('brutal') }}\"", (ROOT / template).read_text()
                )

    def test_page_styles_do_not_pin_the_interface_font(self):
        # A late inline rule would outrank the theme's font choice.
        for template in (
            "app/core/templates/base.html",
            "app/modules/system/sharing/templates/shared_base.html",
        ):
            with self.subTest(template=template):
                self.assertNotIn("'JetBrains Mono'", (ROOT / template).read_text())

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_templates_use_the_themed_label_sizes(self):
        tracked = subprocess.run(
            ["git", "ls-files", "app/*.html", "app/*.py", "static/*.js"],
            capture_output=True,
            text=True,
            cwd=ROOT,
        )
        if tracked.returncode != 0:
            self.skipTest("not a git checkout")
        offenders = [
            path
            for path in tracked.stdout.split()
            if "/tests/" not in path
            and (ROOT / path).is_file()
            and re.search(r"text-\[(7|8|9|10|11)px\]", (ROOT / path).read_text())
        ]
        self.assertEqual([], offenders, "use text-ui-<n>, which the theme can resize")


if __name__ == "__main__":
    unittest.main()
