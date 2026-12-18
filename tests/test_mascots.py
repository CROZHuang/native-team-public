"""Mascots for families that may join later (owner, 2026-12-18), and the visitor for everyone else.

Source-level checks that run on every platform; tests/browser.mjs draws them in a real browser.
"""
import re
import unittest

from native_team import workbench

FAMILIES = ("qwen", "kimi", "glm", "minimax", "grok")
LABELS = {"qwen": "Qwen", "kimi": "Kimi", "glm": "GLM", "minimax": "MiniMax", "grok": "Grok"}


class MascotSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        read = lambda name: (workbench.ASSETS / name).read_text(encoding="utf-8")
        cls.stage, cls.app, cls.css = read("stage.js"), read("app.js"), read("styles.css")
        cls.shells = cls.stage.split("const shells = {", 1)[1].split("\n  };", 1)[0]
        cls.idle = cls.stage.split("const idle = {", 1)[1].split("}[kind];", 1)[0]
        cls.gap = cls.stage.split("const gap = {", 1)[1].split("}[kind];", 1)[0]

    def test_each_family_is_mapped_only_by_its_own_provider_name(self):
        key = self.app.split("const providerKey = (provider) => {", 1)[1].split("\n  };", 1)[0]
        waiting = self.app.split("const awaitingJoin = new Set([", 1)[1].split("]);", 1)[0]
        self.assertEqual(re.findall(r'"([a-z]+)"', waiting), list(FAMILIES))
        self.assertIn("awaitingJoin.has(value) ? value : \"other\"", key)
        label = self.app.split("const providerLabel = (provider) =>", 1)[1].split(";\n", 1)[0]
        for family, name in LABELS.items():
            self.assertIn(f'{family}: "{name}"', label)

    def test_each_family_has_a_shell_a_face_and_its_own_tokens(self):
        paints = set(re.findall(r'^    "([a-z-]+)": \[', self.stage, re.M))
        for kind in FAMILIES + ("other",):
            with self.subTest(kind=kind):
                shell = self.shells.split(f"\n    {kind}: `", 1)[1].split("`,\n", 1)[0]
                for paint in re.findall(r'url\(#stage-([a-z-]+)\)|"([a-z-]+)"\)\}', shell):
                    name = paint[0] or paint[1]
                    self.assertIn(name, paints)
                self.assertRegex(self.idle, rf"\n      {kind}: `")
                self.assertRegex(self.gap, rf"\b{kind}: [0-9.]+")
                self.assertIn(f".bot-{kind} {{ --bot-ink:", self.css)
                self.assertIn(f".bot-{kind} .bot-rim {{ stroke:", self.css)

    def test_each_family_has_its_own_roster_icon_and_card_strip(self):
        icons = self.app.split("const icons = {", 1)[1].split("\n    };", 1)[0]
        for kind in FAMILIES:
            with self.subTest(kind=kind):
                self.assertIn(f"\n      {kind}: '<svg", icons)
                self.assertIn(f'.seat[data-provider="{kind}"] {{ --provider:', self.css)
                self.assertIn(f".avatar-{kind}, .stage .seat .avatar-{kind} {{", self.css)
                self.assertIn(f':root[data-theme="dark"] .stage .seat .avatar-{kind} {{', self.css)

    def test_the_visitor_replaces_the_antenna_robot(self):
        visitor = self.shells.split("\n    other: `", 1)[1].split("`,\n", 1)[0]
        self.assertIn('class="bot-badge"', visitor)
        self.assertNotIn("bot-orb", visitor)

    def test_the_art_is_original_and_names_no_model(self):
        # No vendor artwork is embedded: every shell is inline vector paths, never an image.
        self.assertNotIn("<image", self.shells)
        self.assertNotRegex(self.shells, r"data:image|https?://")
        # The page names families, never a model it has not verified.
        self.assertNotIn("deepseek-", (self.stage + self.app).lower())
        for model in ("qwen3", "qwen4", "kimi-k", "glm-4", "glm-5", "minimax-m", "grok-"):
            self.assertNotIn(model, (self.stage + self.app).lower())

    def test_new_motion_stops_with_the_rest_under_reduced_motion(self):
        blocks = [b.split("\n}", 1)[0] for b in self.css.split("@media (prefers-reduced-motion: reduce)")[1:]]
        self.assertTrue(any(".bot, .bot * { animation: none !important;" in b for b in blocks))
        for name in ("bot-curl", "bot-spectrum", "bot-snip", "bot-snap"):
            self.assertIn(f"@keyframes {name} ", self.css)
            self.assertIn(f"animation: {name} ", self.css)


if __name__ == "__main__":
    unittest.main()
