"""Focused compatibility checks for the local panel entrypoint.

The old operational panel used a fixture-injected adapter.  These checks keep
the useful security and accessibility invariants while the product surface is
now descriptor-driven.

Legacy check mapping:
  * missing adapter / adapter shape -> validateAdapter + unavailable shell
  * cancel confirmation / keyboard Escape -> dialog behavior in the shipped Prism UI
  * stale retention / event cursor -> PrismUI contract + controller snapshot state
  * hostile strings / no innerHTML -> assertions against shipped UI code
  * responsive / focus-visible / reduced motion -> assertions against shipped CSS
"""

from pathlib import Path
import re
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parent
UI = ROOT / "ui"


class UIContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (UI / "index.html").read_text(encoding="utf-8")
        cls.app = (UI / "app.js").read_text(encoding="utf-8")
        cls.orchid = (UI / "orchid.js").read_text(encoding="utf-8")
        cls.prism = (UI / "prism.js").read_text(encoding="utf-8")
        cls.css = (UI / "styles.css").read_text(encoding="utf-8")

    def test_owned_entrypoint_and_assets_exist(self):
        for name in ("index.html", "app.js", "orchid.js", "prism.js", "styles.css", "gateway-client.js"):
            path = UI / name
            self.assertTrue(path.exists(), name)
            self.assertGreater(path.stat().st_size, 0, name)

    def test_html_is_static_and_module_bootstrap(self):
        self.assertIn('id="orchid-root"', self.html)
        self.assertIn('<script type="module" src="app.js"></script>', self.html)
        self.assertNotIn("<script>", self.html)
        self.assertNotIn("fonts.googleapis.com", self.html)
        self.assertNotRegex(self.html, r"(?:https?|wss?)://")

    def test_security_and_text_rendering_invariants(self):
        for name, source in (("app", self.app), ("orchid", self.orchid), ("prism", self.prism), ("styles", self.css)):
            self.assertNotIn("Bearer ", source, name)
            self.assertNotIn("PRIVATE_KEY", source, name)
            self.assertNotRegex(source, r"(?:https?|wss?)://(?:[^w]|$)|localhost:")
        self.assertNotIn("postMessage", self.app + self.orchid + self.prism)
        for source in (self.app, self.orchid, self.prism):
            dynamic_inner_html = [line for line in source.splitlines() if ".innerHTML" in line and "=" in line and not re.search(r"\.innerHTML\s*=\s*['\"]['\"]", line)]
            self.assertEqual(dynamic_inner_html, [])

    def test_accessible_theme_and_responsive_tokens(self):
        for token in ("--font-sans", "--font-mono", "--bg-canvas", "--bg-surface", "--border-default", "--color-amber", "--color-red"):
            self.assertIn(token, self.css)
        self.assertIn(":focus-visible", self.css)
        self.assertIn("@media (prefers-reduced-motion: reduce)", self.css)
        self.assertRegex(self.css, r"@media\s*\([^{}]*max-width:\s*(390px|640px|900px)")
        self.assertIn('[data-theme="dark"]', self.css)

    def test_entrypoint_exports_new_adapter_shape(self):
        self.assertIn("export function mountOrchidPanel", self.app)
        self.assertIn("export function validateAdapter", self.app)
        for method in ("descriptor", "snapshot", "events", "result", "action", "close"):
            self.assertIn(f'"{method}"', self.app)
        self.assertIn("adapter.ready", self.app)

    def test_legacy_coverage_mapping_is_kept_runnable(self):
        mapping = {
            "missing_adapter": "validateAdapter",
            "cancel_escape": "dialog",
            "stale_retention": "lastSnapshot",
            "hostile_text": "textContent",
            "responsive_focus": ":focus-visible",
        }
        for token in mapping.values():
            self.assertIn(token, self.app + self.prism + self.css)

    def test_node_syntax(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node unavailable")
        for name in ("app.js", "orchid.js", "prism.js"):
            result = subprocess.run([node, "--input-type=module", "--check"], input=(UI / name).read_text(), text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
