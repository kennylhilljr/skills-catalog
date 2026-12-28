"""The ctxd-brief description is narrow and its template holds Needs review (EVL-5)."""
import os
import unittest

from freshness import checks

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILL_DIR = os.path.join(ROOT, 'skills', 'ctxd-brief')


def read_body():
    with open(os.path.join(SKILL_DIR, 'SKILL.md'), encoding='utf-8') as f:
        return f.read().split('\n---\n', 1)[1].split('## Changelog')[0]


class DescriptionTest(unittest.TestCase):
    def test_description_names_triggers_and_exclusions(self):
        """EVL-5: the description names its triggers, excludes scope setup and fits 1024 characters."""
        description = checks.read_description(SKILL_DIR)
        for phrase in ('Use when starting a work session', 'ctxd brief', 'project orientation',
                       'sync state', 'Not for creating, setting up or changing a ctxd scope'):
            self.assertIn(phrase, description)
        self.assertLessEqual(len(description), 1024)

    def test_first_sentence_is_within_the_limit(self):
        """EVL-5: the first sentence of the description is within the freshness limit."""
        description = checks.read_description(SKILL_DIR)
        self.assertLessEqual(len(checks.first_sentence(description)), checks.FIRST_SENTENCE_MAX)


class BodyTest(unittest.TestCase):
    def test_template_sections_are_in_order(self):
        """EVL-5: the template lists Needs review first, then the other three sections."""
        template = read_body().split('```')[1]
        positions = [template.find(heading) for heading in (
            '## Session Brief', '### Needs review', '### Context',
            '### Open signals', '### Scope status')]
        self.assertNotIn(-1, positions)
        self.assertEqual(positions, sorted(positions))

    def test_body_limits_commands_and_delivers_in_the_final_message(self):
        """EVL-5: the body allows only the three read commands and answers in the final message."""
        body = read_body()
        for phrase in ('`ctxd brief`', '`ctxd status`', '`ctxd signals`',
                       'Run only the three ctxd commands', 'final message'):
            self.assertIn(phrase, body)
        self.assertNotIn('offer to run', body)


if __name__ == '__main__':
    unittest.main()
