"""Modules working together. A module's own tests may not import another module, so these live here.

Each test names the modules it needs and is skipped in a tree that lacks one:
taking a module out must not turn the suite red.
"""

import asyncio
import unittest
from contextlib import AbstractContextManager
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.contracts.library_viewer_v1 import CONTRACT_ID as LIBRARY_VIEWER
from app.contracts.search_query_v1 import GlobalSearchRequest
from app.core.database import Base
from app.core.module_types import IntegrationContext
from app.core.modules import ModuleRegistry
from tests.module_requirements import requires_modules


class AsyncTransaction:
    def __init__(self, transaction: AbstractContextManager):
        self.transaction = transaction

    async def __aenter__(self):
        return self.transaction.__enter__()

    async def __aexit__(self, exc_type, exc, traceback):
        return self.transaction.__exit__(exc_type, exc, traceback)


class AsyncSessionAdapter:
    def __init__(self, session: Session):
        self.session = session

    def get_bind(self):
        return self.session.get_bind()

    def begin_nested(self):
        return AsyncTransaction(self.session.begin_nested())

    async def get(self, model, identity):
        return self.session.get(model, identity)

    async def scalar(self, statement):
        return self.session.scalar(statement)

    async def scalars(self, statement):
        return self.session.scalars(statement)

    async def execute(self, statement, parameters=None):
        return self.session.execute(statement, parameters or {})

    async def flush(self):
        self.session.flush()

    async def delete(self, instance):
        self.session.delete(instance)

    def add(self, instance):
        self.session.add(instance)


class CrossModuleWiringTests(unittest.TestCase):
    @requires_modules("alllib", "computercraft", "music", "video_archiver")
    def test_product_modules_register_consumed_library_integrations(self):
        registry = ModuleRegistry.discover({"alllib", "computercraft", "music", "video_archiver"})
        providers = registry.integration_providers(LIBRARY_VIEWER)
        self.assertEqual({"alllib", "music", "video_archiver"}, {record.id for record, _ in providers})
        for item in registry.integration_catalog():
            if item["contract"] == LIBRARY_VIEWER:
                self.assertIn("computercraft", item["used_by"])

    def test_every_search_source_names_the_tables_it_is_built_from(self):
        """Search refreshes on a change to one of them; none means a stale index, silently."""
        for record, integration in ModuleRegistry.discover().integration_providers("search.documents.v1"):
            if record.spec.migrations:
                with self.subTest(module=record.id):
                    self.assertTrue(integration.source_tables)

    @requires_modules("planner", "vault")
    def test_the_planner_puts_its_calendar_on_the_vault_page(self):
        template = "planner_space_panel.html"
        self.assertEqual([], ModuleRegistry.discover({"vault"}).ui_panels("vault.space"))
        registry = ModuleRegistry.discover({"planner", "vault"})
        self.assertEqual([template], registry.ui_panels("vault.space"))
        self.assertTrue(any((directory / template).is_file() for directory in registry.template_dirs()))

    @requires_modules("alllib", "music", "search", "vault", "video_archiver")
    def test_global_search_indexes_real_module_providers(self):
        from app.modules.alllib.models import LibMedia
        from app.modules.music.models import Song
        from app.modules.search.integrations import global_search
        from app.modules.vault.models import VaultItem
        from app.modules.video_archiver.models import ArchivedVideo

        ModuleRegistry.discover().import_models()
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        with Session(engine) as sync_session:
            sync_session.add_all(
                [
                    Song(title="Neon Song", author="Test Artist", audio_file_id="music/neon.mp3"),
                    ArchivedVideo(
                        id="zero-escape",
                        title="Zero Escape finale",
                        description="The final archived episode",
                        platform="youtube",
                        channel_name="Archive Channel",
                        duration=120,
                        resolution="1080p",
                        file_path="video_archiver/zero-escape.mp4",
                        status="completed",
                    ),
                    LibMedia(
                        title="Zero Escape novel",
                        slug="zero-escape",
                        media_type="novel",
                    ),
                    VaultItem(
                        entry_type="thought",
                        node_type="note",
                        title="Zero Escape notes",
                        content="Puzzle observations",
                    ),
                ]
            )
            sync_session.commit()
            registry = ModuleRegistry.discover()
            context = IntegrationContext(
                session=AsyncSessionAdapter(sync_session),
                user=SimpleNamespace(id=1),
                registry=registry,
                consumer_id="search",
            )

            # The handler, not registry.invoke_integration: the search page
            # calls it directly.
            result = asyncio.run(
                global_search(GlobalSearchRequest(query="Zero Escape finale", limit=10), context)
            )

            self.assertEqual(
                {"alllib", "vault", "video_archiver"},
                {item.source_module_id for item in result.items},
            )
            self.assertEqual("video_archiver", result.items[0].source_module_id)

        engine.dispose()


if __name__ == "__main__":
    unittest.main()
