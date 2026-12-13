"""Generic Orchid shell contract checks.

The shell must be reusable with an unrelated descriptor and must not import or
branch on product domain modules.
"""

from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parent
ORCHID = ROOT / "ui" / "orchid.js"


class OrchidUIContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = ORCHID.read_text(encoding="utf-8")

    def test_generic_shell_exports(self):
        for name in (
            "makeElement",
            "createOrchidShell",
            "renderCatalog",
            "renderPrimaryNav",
            "renderConnectionBanner",
            "renderDetailRail",
            "renderEvidenceRail",
            "createActionButton",
            "OrchidRecordList",
            "validateTheme",
            "applyTheme",
        ):
            self.assertRegex(self.source, rf"export function {name}")

    def test_generic_shell_has_no_product_domain_import_or_branch(self):
        self.assertNotRegex(self.source, r"(?i)prism|github|provider|attempt|worker|route")
        self.assertNotIn("./prism.js", self.source)
        self.assertNotIn("innerHTML", self.source)

    def test_descriptor_slots_and_truthful_states_are_rendered(self):
        for token in ("descriptor", "screen_id", "actions", "available", "unavailable_reason", "loading", "stale", "offline", "denied", "unknown"):
            self.assertIn(token, self.source)
        self.assertIn("aria-live", self.source)
        self.assertIn("aria-current", self.source)

    def test_consumer_theme_tokens_are_allowlisted_and_validated(self):
        for token in ("THEME_KEYS", "HEX_COLOR", "tokens", "style.setProperty", "data-theme"):
            self.assertIn(token, self.source)
        self.assertIn("--plum", self.source)
        self.assertRegex(self.source, r"\^#")

    def test_untrusted_values_use_text_nodes(self):
        self.assertIn("textContent", self.source)
        self.assertIn("document.createTextNode", self.source)
        self.assertNotRegex(self.source, r"insertAdjacentHTML|outerHTML")


if __name__ == "__main__":
    unittest.main()
