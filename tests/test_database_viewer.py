import unittest
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from app.modules.system.settings import database_view

ROOT = Path(__file__).resolve().parents[1]


def make_engine():
    # One shared in-memory database for every connection the test opens.
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE settings (id INTEGER PRIMARY KEY, key TEXT, value TEXT, "
                "is_secret BOOLEAN NOT NULL DEFAULT 0)"
            )
        )
        connection.execute(
            text(
                "CREATE TABLE accounts (id INTEGER PRIMARY KEY, name TEXT, password_hash TEXT, "
                "wrapped_key BLOB, avatar BLOB, notes TEXT)"
            )
        )
        connection.execute(text("CREATE TABLE log_lines (line TEXT)"))
        connection.execute(
            text(
                "INSERT INTO settings (id, key, value, is_secret) VALUES "
                "(1, 'ui.theme', 'dark', 0), (2, 'mail.password', 'hunter2', 1)"
            )
        )
        for index in range(1, 121):
            connection.execute(
                text(
                    "INSERT INTO accounts (id, name, password_hash, wrapped_key, avatar, notes) "
                    "VALUES (:id, :name, 'argon2$hash', x'0102', x'00010203', :notes)"
                ),
                {"id": index, "name": f"user-{index}", "notes": "x" * 500 if index == 1 else None},
            )
    return engine


class DatabaseViewTests(unittest.TestCase):
    def setUp(self):
        self.engine = make_engine()

    def test_lists_every_table_with_its_column_count(self):
        with self.engine.connect() as connection:
            tables = {item.name: item for item in database_view.list_tables(connection)}
        self.assertEqual(set(tables), {"settings", "accounts", "log_lines"})
        self.assertEqual(tables["accounts"].columns, 6)

    def test_secret_columns_are_masked_and_flags_are_not(self):
        with self.engine.connect() as connection:
            page = database_view.read_table(connection, "accounts")
        masked = {col.name for col in page.columns if col.masked}
        self.assertEqual(masked, {"password_hash", "wrapped_key"})
        names = [col.name for col in page.columns]
        row = page.rows[0]
        self.assertEqual(row[names.index("password_hash")].kind, "masked")
        self.assertEqual(row[names.index("avatar")].text, "<4 bytes>")

    def test_a_row_marked_secret_hides_its_value(self):
        with self.engine.connect() as connection:
            page = database_view.read_table(connection, "settings", descending=False)
        names = [col.name for col in page.columns]
        self.assertFalse(page.columns[names.index("is_secret")].masked)
        values = [row[names.index("value")] for row in page.rows]
        self.assertEqual(values[0].text, "dark")
        self.assertEqual(values[1].kind, "masked")
        self.assertNotIn("hunter2", repr(page.rows))

    def test_pages_by_primary_key_newest_first(self):
        with self.engine.connect() as connection:
            first = database_view.read_table(connection, "accounts", page=1, page_size=50)
            last = database_view.read_table(connection, "accounts", page=99, page_size=50)
            oldest = database_view.read_table(connection, "accounts", descending=False, page_size=50)
        self.assertEqual(first.total, 120)
        self.assertEqual(first.pages, 3)
        self.assertEqual(first.rows[0][0].text, "120")
        self.assertEqual(last.page, 3)  # clamped
        self.assertEqual(len(last.rows), 20)
        self.assertEqual((last.first_row, last.last_row), (101, 120))
        self.assertEqual(oldest.rows[0][0].text, "1")

    def test_long_values_are_clipped_with_the_full_text_in_the_title(self):
        with self.engine.connect() as connection:
            page = database_view.read_table(connection, "accounts", descending=False)
        notes = page.rows[0][[col.name for col in page.columns].index("notes")]
        self.assertTrue(notes.text.endswith("…"))
        self.assertLessEqual(len(notes.text), database_view.MAX_CELL_CHARS + 1)
        self.assertEqual(len(notes.title), 500)

    def test_a_table_without_a_primary_key_still_reads(self):
        with self.engine.connect() as connection:
            page = database_view.read_table(connection, "log_lines")
        self.assertEqual(page.total, 0)
        self.assertEqual(page.order_by, [])

    def test_only_reflected_tables_can_be_read(self):
        with self.engine.connect() as connection:
            for name in ("missing", "settings; DROP TABLE settings", "sqlite_master"):
                with self.subTest(name=name), self.assertRaises(database_view.UnknownTableError):
                    database_view.read_table(connection, name)
            self.assertEqual(len(database_view.list_tables(connection)), 3)

    def test_viewer_never_writes(self):
        """The module that serves the page holds no statement that changes data."""
        source = (ROOT / "app/modules/system/settings/database_view.py").read_text().lower()
        for verb in ("insert(", "update(", "delete(", "drop ", "truncate", ".commit("):
            self.assertNotIn(verb, source, verb)


class DatabaseViewerPageTests(unittest.TestCase):
    def test_route_is_owner_only_and_get_only(self):
        from app.core.security import get_current_user
        from app.modules.system.settings.router import router

        routes = [route for route in router.routes if route.path == "/settings/ui/database"]
        self.assertEqual(len(routes), 1)
        self.assertEqual(routes[0].methods, {"GET"})
        dependency_calls = {dependency.call for dependency in routes[0].dependant.dependencies}
        self.assertIn(get_current_user, dependency_calls)

    def test_template_compiles_and_has_no_script(self):
        from app.core.templates import templates

        self.assertIsNotNone(templates.env.get_template("database_viewer.html"))
        source = (ROOT / "app/modules/system/settings/templates/database_viewer.html").read_text()
        self.assertNotIn("<script", source)
        self.assertNotIn("|safe", source)

    def test_system_menu_links_to_the_viewer(self):
        base = (ROOT / "app/core/templates/base.html").read_text()
        self.assertEqual(base.count('"/settings/ui/database"'), 2)


if __name__ == "__main__":
    unittest.main()
