"""MIKU was taken out of main (branch archive/miku). These pin what that left behind."""

import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_module_build():
    spec = importlib.util.spec_from_file_location("module_build", ROOT / "scripts/module_build.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RetiredModuleTests(unittest.TestCase):
    def test_runtime_and_build_agree_on_what_is_retired(self):
        from app.core.modules import RETIRED_MODULE_IDS

        self.assertEqual(set(RETIRED_MODULE_IDS), set(load_module_build().RETIRED_MODULES))
        self.assertIn("miku", RETIRED_MODULE_IDS)

    def test_an_old_env_naming_miku_still_starts(self):
        """`ENABLED_MODULES=...,miku` or an installed marker with miku must not refuse to boot."""
        from app.core.modules import ModuleRegistry

        registry = ModuleRegistry.discover(
            {"auth", "settings", "sharing", "music", "miku"},
            {"auth", "settings", "sharing", "music", "miku"},
            strict_enabled=True,
            strict_installed=True,
        )
        self.assertNotIn("miku", registry.unknown_enabled_ids)
        self.assertNotIn("miku", registry.unknown_installed_ids)
        self.assertIsNone(registry._records.get("miku"))

    def test_a_build_naming_miku_skips_it(self):
        module_build = load_module_build()
        catalog = module_build.load_catalog(ROOT / "module-build.json")
        selected = module_build.resolve_modules(catalog, "music,miku")
        self.assertIn("music", selected)
        self.assertNotIn("miku", selected)

    def test_nothing_shipped_still_points_at_the_assistant(self):
        base = (ROOT / "app/core/templates/base.html").read_text()
        self.assertNotIn("miku_assistant", base)
        self.assertNotIn("miku-assistant.js", base)
        compose = (ROOT / "docker-compose.yml").read_text()
        for service in ("agent-runtime:", "miku-llm:", "miku-voice:", "miku-stt:", "voice-init:"):
            self.assertNotIn(service, compose)
        self.assertFalse((ROOT / "app/modules/miku").exists())


class NotificationDeliveryTests(unittest.TestCase):
    """Planner reminders used to reach the owner only through MIKU's side chat."""

    def test_every_page_polls_for_notices(self):
        base = (ROOT / "app/core/templates/base.html").read_text()
        self.assertIn('src="/static/notifications.js', base)
        script = (ROOT / "static/notifications.js").read_text()
        self.assertIn("/api/notifications", script)
        self.assertIn("textContent", script)
        self.assertNotIn("innerHTML", script)

    def test_endpoint_is_owner_only_and_mounted(self):
        from app.core.notifications_router import router
        from app.core.security import get_current_user

        routes = [route for route in router.routes if route.path == "/api/notifications"]
        self.assertEqual(len(routes), 1)
        self.assertEqual(routes[0].methods, {"GET"})
        calls = {dependency.call for dependency in routes[0].dependant.dependencies}
        self.assertIn(get_current_user, calls)
        main = (ROOT / "app/main.py").read_text()
        self.assertIn("app.include_router(notifications_router)", main)


if __name__ == "__main__":
    unittest.main()
