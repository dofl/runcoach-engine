"""Every CSS variable in use exists, so both themes get their own colour instead of a fixed fallback."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "web"
CSS = (WEB / "static" / "app.css").read_text(encoding="utf-8")
USED = re.compile(r"var\(\s*(--[\w-]+)")
DEFINED = re.compile(r"(?<![\w-])(--[\w-]+)\s*:")


def block(selector: str) -> dict[str, str]:
    """The variables in the first rule with exactly this selector."""
    body = re.search(rf"^{re.escape(selector)} \{{(.*?)^\}}", CSS, re.S | re.M).group(1)
    return dict(re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", body))


def contrast(a: str, b: str) -> float:
    def luminance(colour: str) -> float:
        parts = [int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
        r, g, b = (p / 12.92 if p <= 0.03928 else ((p + 0.055) / 1.055) ** 2.4 for p in parts)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


class DarkModeTests(unittest.TestCase):
    def test_every_css_variable_in_use_is_defined(self) -> None:
        known = set(DEFINED.findall(CSS))
        sources = [p for p in WEB.rglob("*") if p.suffix in (".css", ".js", ".py", ".html") and not p.name.startswith("leaflet")]
        self.assertGreater(len(sources), 15)
        missing = {
            f"{path.relative_to(WEB)}:{nr} {name}"
            for path in sources
            for nr, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
            for name in USED.findall(line)
            if name not in known
        }
        self.assertEqual(missing, set())

    def test_dark_theme_only_overrides_variables_of_the_light_theme(self) -> None:
        self.assertEqual(set(block(':root[data-theme="dark"]')) - set(block(":root")), set())

    def test_dark_text_is_readable(self) -> None:
        dark = block(':root[data-theme="dark"]')
        for text in ("--text", "--text-2", "--text-3", "--text-muted", "--brand", "--red"):
            for surface in ("--bg", "--surface", "--surface-alt"):
                with self.subTest(text=text, surface=surface):
                    self.assertGreaterEqual(contrast(dark[text], dark[surface]), 4.5)
        for fill in ("--brand-fill", "--brand-hover", "--green-fill", "--red-fill", "--tao-teal"):
            with self.subTest(fill=fill):
                self.assertGreaterEqual(contrast("#ffffff", dark[fill]), 4.5)


if __name__ == "__main__":
    unittest.main()
