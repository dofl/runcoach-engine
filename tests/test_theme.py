"""Theme choice Automatisch / Licht / Donker: set in the page head before the first paint, switched in Settings."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest

from tests.base import RunCoachTestCase
from tests.test_dark_mode import block
from web.ui import render_dashboard, render_login_page

# Runs the head script against a fake browser; `steps` then changes the device or the choice.
HARNESS = """
const [script, stored, dark, blocked, steps] = JSON.parse(process.argv[1]);
const attrs = {}, meta = {}, store = stored === null ? {} : { rc_theme: stored }, listeners = [];
const device = { matches: dark, addEventListener: (_, fn) => listeners.push(fn) };
global.window = { matchMedia: () => device };
global.document = {
  documentElement: { setAttribute: (k, v) => { attrs[k] = v; } },
  querySelector: () => meta,
  dispatchEvent: () => {},
};
const fail = () => { throw new Error('SecurityError'); };
Object.defineProperty(global, 'localStorage', { get: blocked ? fail : () => ({
  getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = v; } }) });
const seen = [];
const look = () => seen.push([window.rcTheme.get(), attrs['data-theme'], meta.content, store.rc_theme || null]);
eval(script);
look();
for (const [kind, value] of steps) {
  if (kind === 'device') { device.matches = value; listeners.forEach((fn) => fn()); }
  else window.rcTheme.set(value);
  look();
}
console.log(JSON.stringify(seen));
"""


class ThemePageTests(RunCoachTestCase):
    def pages(self) -> dict[str, str]:
        user = {"username": "runner_b", "athlete_id": "runner_b", "is_admin": False}
        return {
            "login": render_login_page(settings=self.settings, db=self.db),
            "dashboard": render_dashboard(self.service, "runner_b", session_user=user, active_tab="settings", section="account"),
        }

    def test_theme_script_runs_before_anything_paints(self) -> None:
        for name, page in self.pages().items():
            with self.subTest(page=name):
                head = page.split("</head>")[0]
                script = head.index("window.rcTheme")
                self.assertLess(head.index('name="theme-color"'), script)
                self.assertLess(script, head.index('rel="stylesheet"'))

    def test_settings_offer_three_choices_with_automatic_as_default(self) -> None:
        page = self.pages()["dashboard"]
        radios = re.findall(r'<input type="radio" name="rc_theme" value="(\w+)"[^>]*?( checked)?>', page)
        self.assertEqual(radios, [("auto", " checked"), ("light", ""), ("dark", "")])
        self.assertIn('<legend class="fld">Thema</legend>', page)
        self.assertIn("Je keuze geldt alleen voor dit apparaat.", page)
        self.assertIn("Kies dan zelf Donker.", page)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_head_script(self) -> None:
        script = re.search(r"<script>(.*?)</script>", self.pages()["login"], re.S).group(1)
        bar = {"light": block(":root")["--nav-bg"], "dark": block(':root[data-theme="dark"]')["--nav-bg"]}

        def run(stored, dark, blocked=False, steps=()):
            args = json.dumps([script, stored, dark, blocked, list(steps)])
            res = subprocess.run(["node", "-e", HARNESS, args], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            seen = json.loads(res.stdout)
            for _, theme, colour, _ in seen:
                self.assertEqual(colour, bar[theme])
            return [(choice, theme, saved) for choice, theme, _, saved in seen]

        # Never chosen, or something unknown: follow the device, also while the page is open
        self.assertEqual(
            run(None, True, steps=[("device", False), ("device", True)]),
            [("auto", "dark", None), ("auto", "light", None), ("auto", "dark", None)],
        )
        self.assertEqual(run("blue", False), [("auto", "light", "blue")])
        # An existing choice stays, whatever the device does
        self.assertEqual(run("light", True, steps=[("device", True)]), [("light", "light", "light")] * 2)
        self.assertEqual(run("dark", False), [("dark", "dark", "dark")])
        # Choosing by hand and going back to automatic
        self.assertEqual(
            run(None, False, steps=[("set", "dark"), ("set", "auto")]),
            [("auto", "light", None), ("dark", "dark", "dark"), ("auto", "light", "auto")],
        )
        # Blocked storage: follows the device, a choice still works on this page
        self.assertEqual(
            run("light", True, blocked=True, steps=[("set", "light")]),
            [("auto", "dark", "light"), ("light", "light", "light")],
        )


if __name__ == "__main__":
    unittest.main()
