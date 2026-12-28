"""Guards for the ctxd-brief fixes from the codex eval regression (issue #348)."""

import pathlib
import re
import unittest

SKILL = pathlib.Path(__file__).resolve().parents[1] / "skills" / "ctxd-brief" / "SKILL.md"


class CtxdBriefSkillTest(unittest.TestCase):
    def setUp(self):
        self.text = SKILL.read_text(encoding="utf-8")

    def test_description_excludes_scope_changes(self):
        description = re.search(r"^description: (.*)$", self.text, re.M).group(1)
        self.assertIn("read-only", description)
        self.assertIn("Not for setting up, changing or syncing ctxd scopes.", description)

    def test_template_puts_needs_review_above_context(self):
        template = re.search(r"^```\n(.*?)^```", self.text, re.M | re.S).group(1)
        order = [template.index(h) for h in ("## Session Brief", "### Needs review", "### Context")]
        self.assertEqual(order, sorted(order))


if __name__ == "__main__":
    unittest.main()
