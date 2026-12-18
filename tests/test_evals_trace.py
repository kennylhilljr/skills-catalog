"""Tests of eval trace parsing and grading (SPEC EVL-3, EVL-4; DESIGN 7.3).

Fixtures under tests/fixtures/evals/ are real traces recorded with
`claude -p --output-format stream-json --verbose` (Claude Code 2.1.345) and
`codex exec --json` (codex-cli 0.178.0) in a throwaway repo holding one skill,
`pirate-greeting`, then trimmed and scrubbed (machine paths made relative).
`*_fired`, `*_mention`, `*_list` and `claude_denied` are otherwise unedited;
the
`*_no_result`, `*_unanswered` and `claude_cli_error` files are those traces
with one event removed or changed. The grader is always a fake; no test runs
a CLI or touches the network.
"""

import json
import os
import unittest

from freshness.evals import grade as gmod
from freshness.evals import trace as tmod

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixtures', 'evals')
SKILL = 'pirate-greeting'


def lines(name):
    with open(os.path.join(FIXTURES, name), encoding='utf-8') as handle:
        return handle.read().splitlines()


def claude(name):
    return tmod.parse_claude(lines(name))


def codex(name):
    return tmod.parse_codex(lines(name))


def codex_command(command, status='completed', exit_code=0):
    """A minimal complete Codex trace that runs one shell command."""
    item = {'id': 'item_1', 'type': 'command_execution', 'command': command,
            'aggregated_output': '', 'exit_code': exit_code, 'status': status}
    events = [
        {'type': 'thread.started', 'thread_id': 't'},
        {'type': 'turn.started'},
        {'type': 'item.started', 'item': dict(item, status='in_progress', exit_code=None)},
        {'type': 'item.completed', 'item': item},
        {'type': 'item.completed', 'item': {'id': 'item_2', 'type': 'agent_message', 'text': 'done',
                                            'phase': 'final_answer'}},
        {'type': 'turn.completed', 'usage': {}},
    ]
    return [json.dumps(e) for e in events]


class ClaudeFiredTest(unittest.TestCase):
    def test_skill_tool_call_fires_the_skill(self):
        result = claude('claude_fired.jsonl')
        self.assertEqual(result['fired'], [SKILL])
        self.assertTrue(result['complete'])
        self.assertEqual(result['reason'], '')
        self.assertEqual(result['tool_calls'], 1)
        self.assertTrue(result['result_text'].startswith('Ahoy, matey!'))

    def test_mention_in_text_does_not_fire(self):
        result = claude('claude_mention.jsonl')
        self.assertIn(SKILL, result['result_text'])
        self.assertEqual(result['fired'], [])
        self.assertTrue(result['complete'])

    def test_plugin_prefixed_skill_name_fires_the_folder_name(self):
        events = [json.loads(l) for l in lines('claude_fired.jsonl')]
        for event in events:
            for block in (event.get('message') or {}).get('content') or ():
                if block.get('name') == 'Skill':
                    block['input'] = {'skill': 'catalog:' + SKILL}
        self.assertEqual(tmod.parse_claude(json.dumps(e) for e in events)['fired'], [SKILL])

    def test_skill_call_answered_with_error_still_fires(self):
        events = [json.loads(l) for l in lines('claude_fired.jsonl')]
        for event in events:
            for block in (event.get('message') or {}).get('content') or ():
                if block.get('type') == 'tool_result':
                    block['is_error'] = True
                    block['content'] = 'Unknown skill'
        result = tmod.parse_claude(json.dumps(e) for e in events)
        self.assertEqual(result['fired'], [SKILL])
        self.assertTrue(result['complete'])

    def test_unanswered_skill_call_fires_but_is_incomplete(self):
        result = claude('claude_unanswered.jsonl')
        self.assertEqual(result['fired'], [SKILL])
        self.assertEqual(result['reason'], 'unanswered-tool-call')

    def test_non_json_and_bytes_lines_are_skipped(self):
        raw = ['warning: something on stderr', ''] + [l.encode('utf-8') for l in lines('claude_fired.jsonl')]
        result = tmod.parse_claude(raw)
        self.assertEqual(result['fired'], [SKILL])
        self.assertTrue(result['complete'])


class ClaudeCompleteTest(unittest.TestCase):
    def test_permission_denial_is_incomplete(self):
        result = claude('claude_denied.jsonl')
        self.assertFalse(result['complete'])
        self.assertEqual(result['reason'], 'permission-denied')

    def test_missing_result_event_is_incomplete(self):
        result = claude('claude_no_result.jsonl')
        self.assertFalse(result['complete'])
        self.assertEqual(result['reason'], 'no-result')

    def test_unanswered_tool_call_is_incomplete(self):
        result = claude('claude_unanswered.jsonl')
        self.assertFalse(result['complete'])
        self.assertEqual(result['reason'], 'unanswered-tool-call')

    def test_missing_or_shared_tool_use_ids_are_unanswered(self):
        def trace(use_ids, result_ids):
            events = [{'type': 'assistant', 'message': {'content': [
                dict({'type': 'tool_use', 'name': 'Bash', 'input': {}}, **({'id': i} if i else {})) for i in use_ids]}},
                {'type': 'user', 'message': {'content': [
                    dict({'type': 'tool_result', 'content': 'ok'}, **({'tool_use_id': i} if i else {}))
                    for i in result_ids]}},
                {'type': 'result', 'subtype': 'success', 'is_error': False, 'permission_denials': [],
                 'result': 'done'}]
            return tmod.parse_claude(json.dumps(e) for e in events)
        self.assertTrue(trace(['a', 'b'], ['a', 'b'])['complete'])
        self.assertEqual(trace([None, None], [None])['reason'], 'unanswered-tool-call')
        self.assertEqual(trace(['a', 'a'], ['a'])['reason'], 'unanswered-tool-call')
        self.assertTrue(trace(['a', 'a'], ['a', 'a'])['complete'])

    def test_error_result_is_cli_error(self):
        result = claude('claude_cli_error.jsonl')
        self.assertFalse(result['complete'])
        self.assertEqual(result['reason'], 'cli-error')

    def test_empty_trace_has_no_result(self):
        result = tmod.parse_claude([])
        self.assertEqual((result['complete'], result['reason'], result['fired']), (False, 'no-result', []))


class CodexFiredTest(unittest.TestCase):
    def test_reading_skill_md_fires(self):
        result = codex('codex_fired.jsonl')
        self.assertEqual(result['fired'], [SKILL])
        self.assertTrue(result['complete'])
        self.assertEqual(result['tool_calls'], 2)
        self.assertEqual(result['result_text'], 'Ahoy, matey! Fair winds and a hearty welcome aboard!')

    def test_listing_the_skill_folder_does_not_fire(self):
        result = codex('codex_list.jsonl')
        self.assertEqual(result['result_text'], SKILL)
        self.assertEqual(result['fired'], [])
        self.assertTrue(result['complete'])

    def test_warning_items_are_not_cli_errors(self):
        # The recorded traces carry deprecation warnings as `error` items.
        self.assertIn('"severity": "warning"', '\n'.join(lines('codex_list.jsonl')))
        self.assertEqual(codex('codex_list.jsonl')['reason'], '')

    def test_only_reads_of_skill_md_fire(self):
        cases = {
            "zsh -lc 'cat .agents/skills/pirate-greeting/SKILL.md'": [SKILL],
            "zsh -lc \"head -n 40 work/.claude/skills/pirate-greeting/SKILL.md\"": [SKILL],
            "zsh -lc 'sed -n 1,80p .agents/skills/team/pirate-greeting/SKILL.md'": [SKILL],
            "zsh -lc 'cd work && cat skills/pirate-greeting/SKILL.md | head'": [SKILL],
            "zsh -lc 'dd if=.agents/skills/pirate-greeting/SKILL.md status=none'": [SKILL],
            "zsh -lc 'dd of=.agents/skills/pirate-greeting/SKILL.md count=0'": [],
            "zsh -lc 'env LC_ALL=C cat .agents/skills/pirate-greeting/SKILL.md'": [SKILL],
            "zsh -lc 'command cat .agents/skills/pirate-greeting/SKILL.md'": [SKILL],
            "zsh -lc 'busybox cat .agents/skills/pirate-greeting/SKILL.md'": [SKILL],
            "zsh -lc 'LC_ALL=C sed -n 1,9p .agents/skills/pirate-greeting/SKILL.md'": [SKILL],
            "zsh -lc 'env grep -n Ahoy .agents/skills/pirate-greeting/SKILL.md'": [],
            "zsh -lc 'cat > .agents/skills/pirate-greeting/SKILL.md'": [],
            "zsh -lc 'cat notes.md >> .agents/skills/pirate-greeting/SKILL.md'": [],
            "zsh -lc 'cat < .agents/skills/pirate-greeting/SKILL.md'": [SKILL],
            "zsh -lc 'cat .agents/skills/pirate-greeting/SKILL.md;echo ok'": [SKILL],
            "zsh -lc 'true&&cat .agents/skills/pirate-greeting/SKILL.md|head'": [SKILL],
            "zsh -lc 'echo start\ncat .agents/skills/pirate-greeting/SKILL.md'": [SKILL],
            "zsh -lc 'sudo -u root cat .agents/skills/pirate-greeting/SKILL.md'": [SKILL],
            "zsh -lc 'env -u HOME cat .agents/skills/pirate-greeting/SKILL.md'": [SKILL],
            "zsh -lc 'timeout 10s cat .agents/skills/pirate-greeting/SKILL.md'": [SKILL],
            "zsh -lc 'cat .agents/skills/pirate-greeting/SKILL.md 2>/dev/null'": [SKILL],
            "zsh -lc 'grep -rn pirate .agents/skills/pirate-greeting'": [],
            "zsh -lc 'grep -n Ahoy .agents/skills/pirate-greeting/SKILL.md'": [],
            "zsh -lc 'ls .agents/skills/pirate-greeting/SKILL.md'": [],
            "zsh -lc 'cat .agents/skills/pirate-greeting/README.md'": [],
            "zsh -lc 'cat docs/SKILL.md'": [],
            "zsh -lc 'echo skills/pirate-greeting/SKILL.md'": [],
        }
        for command, expected in cases.items():
            with self.subTest(command=command):
                self.assertEqual(tmod.parse_codex(codex_command(command))['fired'], expected)

    def test_failed_read_still_fires(self):
        trace = codex_command("zsh -lc 'cat .agents/skills/pirate-greeting/SKILL.md'", 'failed', 1)
        result = tmod.parse_codex(trace)
        self.assertEqual(result['fired'], [SKILL])
        self.assertTrue(result['complete'])

    def test_unanswered_read_fires_but_is_incomplete(self):
        result = codex('codex_unanswered.jsonl')
        self.assertEqual(result['fired'], [SKILL])
        self.assertEqual(result['reason'], 'unanswered-tool-call')

    def test_command_as_argument_list_fires(self):
        events = [json.loads(l) for l in codex_command('x')]
        events[3]['item']['command'] = ['bash', '-lc', 'tail -n 5 .agents/skills/pirate-greeting/SKILL.md']
        self.assertEqual(tmod.parse_codex(json.dumps(e) for e in events)['fired'], [SKILL])

    def test_parsed_read_action_fires(self):
        trace = [json.loads(l) for l in codex_command("zsh -lc 'true'")]
        trace[3]['item']['command_actions'] = [
            {'type': 'read', 'name': 'SKILL.md', 'path': '.agents/skills/pirate-greeting/SKILL.md'}]
        self.assertEqual(tmod.parse_codex(json.dumps(e) for e in trace)['fired'], [SKILL])


class CodexCompleteTest(unittest.TestCase):
    def test_declined_command_is_permission_denied(self):
        trace = codex_command("zsh -lc 'touch out.txt'", 'declined', None)
        result = tmod.parse_codex(trace)
        self.assertFalse(result['complete'])
        self.assertEqual(result['reason'], 'permission-denied')

    def test_missing_turn_completed_is_no_result(self):
        result = codex('codex_no_result.jsonl')
        self.assertFalse(result['complete'])
        self.assertEqual(result['reason'], 'no-result')

    def test_unanswered_tool_call_is_incomplete(self):
        result = codex('codex_unanswered.jsonl')
        self.assertFalse(result['complete'])
        self.assertEqual(result['reason'], 'unanswered-tool-call')

    def test_started_item_without_id_is_unanswered(self):
        events = [json.loads(l) for l in codex_command("zsh -lc 'true'")]
        events.insert(2, {'type': 'item.started', 'item': {'type': 'command_execution', 'command': 'ls'}})
        result = tmod.parse_codex(json.dumps(e) for e in events)
        self.assertEqual(result['reason'], 'unanswered-tool-call')

    def test_two_starts_with_one_completion_are_unanswered(self):
        events = [json.loads(l) for l in codex_command("zsh -lc 'true'")]
        events.insert(2, dict(events[2]))
        result = tmod.parse_codex(json.dumps(e) for e in events)
        self.assertEqual(result['reason'], 'unanswered-tool-call')
        self.assertEqual(result['tool_calls'], 2)

    def test_turn_failed_is_cli_error(self):
        trace = codex_command("zsh -lc 'true'")[:-1] + [json.dumps({'type': 'turn.failed',
                                                                           'error': {'message': 'x'}})]
        result = tmod.parse_codex(trace)
        self.assertEqual((result['complete'], result['reason']), (False, 'cli-error'))


class FakeCall:
    def __init__(self, reply):
        self.reply = reply
        self.prompts = []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


EXPECTATIONS = ['The reply starts with "Ahoy, matey!"', 'The reply is a single line']


class GradeTest(unittest.TestCase):
    def test_incomplete_trace_is_not_graded(self):
        call = FakeCall('{"results": []}')
        for name in ('claude_denied.jsonl', 'claude_no_result.jsonl', 'claude_unanswered.jsonl'):
            with self.subTest(name=name):
                self.assertIsNone(gmod.grade(claude(name), EXPECTATIONS, call))
        self.assertIsNone(gmod.grade(codex('codex_no_result.jsonl'), EXPECTATIONS, call))
        self.assertEqual(call.prompts, [])

    def test_json_verdict_is_parsed(self):
        reply = json.dumps({'results': [{'index': 1, 'pass': True, 'evidence': 'It starts with Ahoy, matey!'},
                                        {'index': 2, 'pass': False, 'evidence': 'Two lines'}]})
        call = FakeCall(reply)
        graded = gmod.grade(claude('claude_fired.jsonl'), EXPECTATIONS, call)
        self.assertEqual([g['result'] for g in graded], ['pass', 'fail'])
        self.assertEqual([g['expectation'] for g in graded], EXPECTATIONS)
        self.assertEqual(graded[0]['evidence'], 'It starts with Ahoy, matey!')
        self.assertEqual(len(call.prompts), 1)

    def test_fenced_json_is_not_strict_json(self):
        reply = '```json\n{"results": [{"index": 1, "pass": true}, {"index": 2, "pass": true}]}\n```'
        graded = gmod.grade(codex('codex_fired.jsonl'), EXPECTATIONS, FakeCall(reply))
        self.assertEqual([g['result'] for g in graded], ['error', 'error'])

    def test_non_json_reply_is_an_error_not_a_pass(self):
        for reply in ('All expectations pass.', '', '{"results": "yes"}', '[true, true]', None):
            with self.subTest(reply=reply):
                graded = gmod.grade(claude('claude_fired.jsonl'), EXPECTATIONS, FakeCall(reply))
                self.assertEqual([g['result'] for g in graded], ['error', 'error'])

    def test_missing_duplicate_or_non_boolean_verdicts_are_errors(self):
        reply = json.dumps({'results': [{'index': 1, 'pass': 'true'},
                                        {'index': 2, 'pass': True}, {'index': 2, 'pass': False}]})
        graded = gmod.grade(claude('claude_fired.jsonl'), EXPECTATIONS, FakeCall(reply))
        self.assertEqual([g['result'] for g in graded], ['error', 'error'])
        reply = json.dumps({'results': [{'index': 2, 'pass': True}]})
        graded = gmod.grade(claude('claude_fired.jsonl'), EXPECTATIONS, FakeCall(reply))
        self.assertEqual([g['result'] for g in graded], ['error', 'pass'])

    def test_grader_call_failure_is_an_error(self):
        graded = gmod.grade(claude('claude_fired.jsonl'), EXPECTATIONS, FakeCall(RuntimeError('exit 1')))
        self.assertEqual([g['result'] for g in graded], ['error', 'error'])

    def test_prompt_holds_expectations_and_no_home_path(self):
        home = '/' + 'Users' + '/someone/'
        trace = claude('claude_fired.jsonl')
        trace['transcript'] = trace['transcript'] + ['tool call Read: {"file_path": "%sproj/notes.md"}' % home]
        trace['result_text'] = 'Saved under %sproj' % home.rstrip('/')
        call = FakeCall('{"results": [{"index": 1, "pass": true}, {"index": 2, "pass": true}]}')
        gmod.grade(trace, EXPECTATIONS, call)
        prompt = call.prompts[0]
        for expectation in EXPECTATIONS:
            self.assertIn(expectation, prompt)
        self.assertIn('Ahoy, matey! Welcome aboard', prompt)
        self.assertIn('~/proj/notes.md', prompt)
        self.assertNotIn('/' + 'Users' + '/', prompt)
        self.assertNotIn('/' + 'home' + '/', prompt)
        self.assertNotIn('someone', prompt)

    def test_long_expectation_is_kept_whole(self):
        expectation = 'The reply mentions ' + ' and '.join('item %d' % i for i in range(200)) + ' at the end'
        call = FakeCall('{"results": [{"index": 1, "pass": true}]}')
        gmod.grade(claude('claude_fired.jsonl'), [expectation], call)
        self.assertIn(expectation, call.prompts[0])

    def test_prompt_is_trimmed_to_the_end_of_a_long_transcript(self):
        trace = claude('claude_fired.jsonl')
        trace['transcript'] = ['assistant: filler %d' % i for i in range(5000)] + trace['transcript']
        call = FakeCall('{"results": []}')
        gmod.grade(trace, EXPECTATIONS, call)
        prompt = call.prompts[0]
        self.assertLess(len(prompt), gmod.TRANSCRIPT_MAX + 2000)
        self.assertIn('[earlier transcript trimmed]', prompt)
        self.assertIn('Ahoy, matey! Welcome aboard', prompt)


if __name__ == '__main__':
    unittest.main()
