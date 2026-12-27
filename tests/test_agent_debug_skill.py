"""The agent-debug report must not copy secrets out of logs (#331)."""
import os
import unittest

SKILL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     'skills', 'agent-debug', 'SKILL.md')


def read_skill():
    with open(SKILL, encoding='utf-8') as f:
        return f.read()


def output_section():
    return read_skill().split('## Output format')[1].split('## Changelog')[0].lower()


class OutputFormatTest(unittest.TestCase):
    def test_quoted_evidence_is_redacted(self):
        section = output_section()
        self.assertIn('redact', section)
        for word in ('secrets', 'tokens', 'personal data', '[redacted]'):
            self.assertIn(word, section)

    def test_final_message_is_self_contained(self):
        section = output_section()
        self.assertIn('self-contained', section)
        self.assertIn('even if', section)

    def test_line_numbers_are_read_before_citing(self):
        self.assertIn('nl -ba', output_section())

    def test_fix_only_request_leaves_files_unedited(self):
        self.assertIn('without editing files', output_section())
        self.assertNotIn('fix it before continuing', read_skill().split('## Changelog')[0])

    def test_verification_names_the_logged_error_when_there_is_one(self):
        self.assertIn('if a logged error exists, name the one that should disappear', output_section())

    def test_verification_without_a_logged_error_names_a_success_condition(self):
        section = output_section()
        self.assertIn('otherwise name an observable success condition', section)
        self.assertIn('iteration limit', section)
        self.assertIn('expected output', section)


if __name__ == '__main__':
    unittest.main()
