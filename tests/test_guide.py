"""The shared guide: layer order, pass-through, comments, live edits."""

import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sah_agents import config, guide  # noqa: E402

NOW = datetime(2026, 12, 3, 18, 30, tzinfo=timezone.utc)


class GuideTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = config.defaults()
        self.cfg["guide"]["dir"] = self.tmp.name
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def prompt(self):
        return guide.system_prompt(self.cfg, "cal", "Your role: scheduler.", now=NOW)

    def write(self, name, text):
        p = self.dir / name
        p.write_text(text)
        os.utime(p, (time.time() + 5, time.time() + 5))   # a fresh mtime, so the cache re-reads

    def test_templates_only_defaults(self):
        p = self.prompt()
        self.assertIn("You are cal, one of several agents", p)
        self.assertIn("Your role: scheduler.", p)
        self.assertIn("Thursday December 3, 2026, 6:30 PM UTC", p)
        self.assertIn("## Defaults", p)
        self.assertIn("Internet resources are sources only", p)
        self.assertIn("Do not alter anything outside the local network.", p)
        self.assertIn("## Morals\n- Do not commit crime.", p)
        self.assertLess(p.index("## Morals"), p.index("## Defaults"))
        self.assertNotIn("## User guidelines", p)
        self.assertNotIn("<!--", p)                      # comments stripped

    def test_order_and_precedence_sentence(self):
        self.write("morals.md", "- Never deceive anyone.")
        self.write("user_guidelines.md", "<!-- note -->\n- Call me Dan.")
        p = self.prompt()
        self.assertLess(p.index("## Morals"), p.index("## User guidelines"))
        self.assertLess(p.index("## User guidelines"), p.index("## Defaults"))
        self.assertIn("the earlier section wins: Morals, then User guidelines, then Defaults", p)
        self.assertNotIn("note", p)

    def test_live_edit_and_own_file_wins(self):
        self.write("defaults.md", "- Be verbose.")
        self.assertIn("- Be verbose.", self.prompt())
        self.assertNotIn("Be curt", self.prompt())
        self.write("defaults.md", "- Be brief.")
        self.assertIn("- Be brief.", self.prompt())

    def test_init_copies_without_overwriting(self):
        self.write("user_guidelines.md", "- mine")
        made = guide.init(self.cfg)
        self.assertEqual(sorted(Path(m).name for m in made), ["defaults.md", "morals.md"])
        self.assertEqual((self.dir / "user_guidelines.md").read_text(), "- mine")


if __name__ == "__main__":
    unittest.main()
