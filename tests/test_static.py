"""Checks on the browser UI in studio/static (no build step, offline, documented routes only)."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "studio" / "static"


def documented_routes() -> list[re.Pattern]:
    """Turn every `METHOD | /path` row of docs/API.md into a regex (<id>, <cid>... match one segment)."""
    text = (ROOT / "docs" / "API.md").read_text()
    pats = []
    for path in re.findall(r"\|\s*(?:GET|POST|PATCH|DELETE|PUT)\s*\|\s*`([^`]+)`", text):
        path = path.split("?")[0]
        rx = re.escape(path)
        rx = re.sub(r"<[^>]+>", "[^/]+", rx.replace(r"\<", "<").replace(r"\>", ">"))
        pats.append(re.compile(rf"^{rx}$"))
    return pats


class StaticUiTests(unittest.TestCase):
    def test_files_exist(self):
        for name in ("index.html", "app.js", "styles.css"):
            self.assertTrue((STATIC / name).is_file(), name)

    def test_no_outside_scripts_fonts_or_styles(self):
        for name in ("index.html", "app.js", "styles.css"):
            text = (STATIC / name).read_text()
            self.assertNotRegex(text, r"(src|href)\s*=\s*[\"']https?://", name)
            self.assertNotRegex(text, r"@import|url\(\s*[\"']?https?://", name)
            self.assertNotIn("fonts.googleapis", text, name)

    def test_app_only_calls_documented_routes(self):
        js = (STATIC / "app.js").read_text()
        # Paths the app requests: string / template literals that start with /api/.
        used = set(re.findall(r"[`\"'](/api/[^`\"'?]*)", js))
        self.assertTrue(used, "expected API calls in app.js")
        routes = documented_routes()
        for path in used:
            concrete = re.sub(r"\$\{[^}]+\}", "x", path)
            self.assertTrue(any(r.match(concrete) for r in routes), f"undocumented route used: {path}")

    def test_legacy_jobs_form_is_gone(self):
        js = (STATIC / "app.js").read_text()
        self.assertNotIn("/api/jobs", js)


if __name__ == "__main__":
    unittest.main()
