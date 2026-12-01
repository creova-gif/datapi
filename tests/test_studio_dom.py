"""Static consistency checks for the Studio single-file UI.

Catches the class of bug fixed in PR #16: JavaScript referencing element
IDs that don't exist in the HTML (which threw during top-level script
execution and left every panel dead).

NOTE: tests live in a unittest.TestCase because `python -m unittest
discover` does not collect module-level `def test_*` functions — this
file previously ran zero checks in CI.
"""

import re
import unittest
from pathlib import Path

STUDIO_HTML = Path(__file__).resolve().parents[1] / "datapi" / "studio" / "index.html"


def _html() -> str:
    return STUDIO_HTML.read_text(encoding="utf-8")


def _defined_ids(html: str) -> set[str]:
    return set(re.findall(r'\bid="([^"]+)"', html))


# Elements intentionally absent from the markup: every reference is
# null-guarded (`if (x)` / `x &&`) so the JS tolerates their absence.
OPTIONAL_IDS = frozenset(
    {
        "sim-scenario-select",
        "sim-btn-cursor",
        "sim-btn-problem",
        "sim-btn-analytics",
        "sim-content-type-badge",
    }
)


class StudioDomTests(unittest.TestCase):
    def test_every_getelementbyid_resolves_to_an_element(self):
        """All getElementById refs must resolve; `a || b` chains need >=1 hit."""
        html = _html()
        defined = _defined_ids(html)

        fallback = set(re.findall(r"\|\|\s*document\.getElementById\('([^']+)'\)", html))
        refs = set(re.findall(r"getElementById\('([^']+)'\)", html))
        missing = sorted(refs - fallback - defined - OPTIONAL_IDS)
        self.assertFalse(missing, f"getElementById references missing element ids: {missing}")

    def test_optional_ids_stay_null_guarded(self):
        """Guarded-optional elements must never be touched without a null check."""
        src = _html()
        unguarded = []
        for oid in OPTIONAL_IDS:
            var = re.findall(
                rf"(?:const|let|var)\s+(\w+)\s*=\s*document\.getElementById\('{oid}'\)",
                src,
            )
            for name in var:
                if not re.search(rf"if\s*\(\s*{name}\b|{name}\s*&&|\b{name}\s*\?", src):
                    unguarded.append(f"{name} ({oid})")
        self.assertFalse(unguarded, f"optional elements used without null guards: {unguarded}")

    def test_critical_wiring_elements_exist(self):
        html = _html()
        for el in ("editor-code", "editor-tabs", "ec-path-symbol", "file-tree"):
            self.assertIn(f'id="{el}"', html, f"missing #{el}")

    def test_data_panel_targets_exist(self):
        html = _html()
        defined = _defined_ids(html)
        panels = set(re.findall(r'data-panel="([^"]+)"', html))
        missing = sorted(panels - defined)
        self.assertFalse(missing, f"data-panel targets without matching ids: {missing}")

    def test_onclick_handlers_are_defined(self):
        html = _html()
        handlers = set(re.findall(r'onclick="(\w+)\(', html))
        defined_fns = set(re.findall(r"function\s+(\w+)\s*\(", html)) | set(
            re.findall(r"(?:const|let|var)\s+(\w+)\s*=", html)
        )
        missing = sorted(handlers - defined_fns)
        self.assertFalse(missing, f"onclick handlers with no function definition: {missing}")

    def test_diff_view_elements_and_functions_exist(self):
        """Version-diff UI: toggle button, stats span, and diff engine wired up."""
        html = _html()
        for el in ("btn-diff-toggle", "diff-stats"):
            self.assertIn(f'id="{el}"', html, f"missing #{el}")
        for fn in ("diffLines", "renderDiffIntoEditor", "hasDiffBaseline"):
            self.assertRegex(html, rf"function\s+{fn}\s*\(", f"missing function {fn}")
        self.assertIn("state.prevFiles", html, "prevFiles snapshot not wired into state")

    def test_diff_toggle_listener_is_registered(self):
        html = _html()
        self.assertRegex(
            html,
            r"getElementById\('btn-diff-toggle'\)\.addEventListener\('click'",
            "diff toggle has no click listener",
        )

    def test_no_banned_brand_claims_or_legacy_names(self):
        html = _html().lower()
        banned = [
            "self-maintaining",
            "self-healing",
            "autonomous",
            "raw data in. production apis out",
            "apigen",
            "creova-gif/api-gen",
        ]
        found = [b for b in banned if b in html]
        self.assertFalse(found, f"banned brand strings present: {found}")
