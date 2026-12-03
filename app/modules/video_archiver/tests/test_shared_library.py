"""The page a public video share opens: a small library, not the owner's dashboard."""

import json
import unittest

from starlette.requests import Request

from app.core.templates import templates


def render(**context) -> str:
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/s/share-1",
            "query_string": b"",
            "headers": [],
            "server": ("testserver", 80),
            "scheme": "http",
            "root_path": "",
        }
    )
    template = templates.env.get_template("video_dashboard.html")
    return template.render(request=request, **context)


class SharedVideoLibraryTests(unittest.TestCase):
    def shared(self, lang: str) -> str:
        return render(module_base="shared_base.html", shared_mode=True, user=None, lang=lang, share=None)

    def test_a_share_gets_the_library_and_not_the_owner_dashboard(self):
        page = self.shared("en")
        self.assertIn('id="shared-video-library"', page)
        self.assertNotIn("initVideoDashboard", page)
        self.assertNotIn('id="btn-tab-download"', page)
        # The share renderer rewrites this prefix to /s/{id}/api/video-archiver.
        self.assertIn("'/api/video-archiver/videos'", page)

    def test_library_text_is_translated(self):
        english = self.shared("en")
        russian = self.shared("ru")
        self.assertIn("Search shared videos...", english)
        self.assertIn("Поиск по видео...", russian)
        # tojson escapes non-ASCII; json.dumps does the same.
        self.assertIn(json.dumps("Без названия"), russian)
        self.assertNotIn("Search shared videos...", russian)

    def test_the_library_writes_titles_as_text(self):
        page = self.shared("en")
        start = page.index('id="shared-video-library"')
        library = page[start : page.index("</script>", start)]
        self.assertIn("textContent", library)
        self.assertNotIn("innerHTML", library)


if __name__ == "__main__":
    unittest.main()
