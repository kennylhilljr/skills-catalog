"""The agent-debug report must not copy secrets out of logs (#331)."""
import os
import unittest

SKILL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     'skills', 'agent-debug', 'SKILL.md')


class OutputFormatTest(unittest.TestCase):
    def test_quoted_evidence_is_redacted(self):
        with open(SKILL, encoding='utf-8') as f:
            text = f.read()
        section = text.split('## Output format')[1].split('## Changelog')[0].lower()
        self.assertIn('redact', section)
        for word in ('secrets', 'tokens', 'personal data', '[redacted]'):
            self.assertIn(word, section)


if __name__ == '__main__':
    unittest.main()
