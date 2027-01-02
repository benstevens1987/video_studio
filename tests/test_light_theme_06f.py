"""Light theme (found in a browser run of pull request 15): the thing icons were dark on a dark square and
the yellow links and step bar were about 1.2:1 on the light background. Yellow stays in the dark theme;
in the light one every text colour meets WCAG AA (4.5:1)."""
import re
import unittest
from pathlib import Path

CSS = (Path(__file__).resolve().parent.parent / "studio" / "static" / "styles.css").read_text()


def tokens(selector: str) -> dict:
    block = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", CSS).group(1)
    return dict(re.findall(r"(--[a-z0-9-]+):\s*([^;]+);", block))


def lum(hexcol: str) -> float:
    h = hexcol.strip().lstrip("#")
    c = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    c = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in c]
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]


def contrast(a: str, b: str) -> float:
    x, y = sorted((lum(a), lum(b)))
    return (y + 0.05) / (x + 0.05)


class LightThemeTests(unittest.TestCase):
    dark = tokens(":root")
    light = {**tokens(":root"), **tokens(':root[data-theme="light"]')}

    def test_every_variable_used_is_defined(self):
        used = set(re.findall(r"var\((--[a-z0-9-]+)", CSS))
        defined = set(re.findall(r"(--[a-z0-9-]+):", CSS)) | {"--ar"}   # --ar: set on the element by app.js
        self.assertEqual(used - defined, set(), "an undefined variable falls back to a dark-theme colour")

    def test_yellow_stays_in_the_dark_theme(self):
        self.assertEqual(self.dark["--primary-text"].upper(), "#FFDE59")

    def test_light_theme_text_colours_meet_aa(self):
        for fg in ("--text", "--muted", "--primary-text", "--warn", "--ok", "--danger"):
            for bg in ("--canvas", "--control", "--raise"):
                self.assertGreaterEqual(contrast(self.light[fg], self.light[bg]), 4.5, f"{fg} on {bg}")

    def test_yellow_is_never_text_on_the_canvas(self):
        # Text, links, the step bar's current step and the things' states use --primary-text; --primary is
        # only a fill (with --on-primary text on it).
        for rule in re.findall(r"[^{}]+\{[^}]*\}", CSS):
            body = rule.split("{", 1)[1]
            self.assertNotRegex(body, r"(?<![-\w])color:\s*var\(--primary\)", rule.strip()[:80])
        step = re.search(r'\.steps-nav \.step\[aria-current="step"\]\s*\{([^}]*)\}', CSS).group(1)
        self.assertIn("var(--primary-text)", step)
        for sel in (".link-btn", ".thing-state", ".text-link"):
            self.assertIn("var(--primary-text)", re.search(r"(?m)^" + re.escape(sel) + r"\s*\{([^}]*)\}", CSS).group(1), sel)

    def test_thing_icons_sit_on_the_themes_own_square(self):
        icon = re.search(r"\.thing-icon\s*\{([^}]*)\}", CSS).group(1)
        self.assertIn("var(--control)", icon)
        self.assertIn("color: var(--text)", icon)
        self.assertGreaterEqual(contrast(self.light["--text"], self.light["--control"]), 4.5)


if __name__ == "__main__":
    unittest.main()
