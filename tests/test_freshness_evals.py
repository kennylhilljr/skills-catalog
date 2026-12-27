"""Tests of the Mac half's eval step, M6 part 6 (EVL-5, EVL-10, FRS-9).

Parts 3 to 5 are real where they are pure (scores, schedule state, the
grader prompt) and faked where they reach outside: no session starts, no
CLI runs and no network or GitHub request leaves the test. The fake
executor returns a parsed trace directly, through a patched
`nightly.parse`.
"""

import copy
import datetime
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from freshness import age
from freshness import finding as fmod
from freshness import route as rmod
from freshness import run as runmod
from freshness import state as smod
from freshness.evals import nightly
from freshness.evals import schedule

from tests import test_freshness_run as trun

ROOT = trun.ROOT
NOW = trun.NOW
VERSIONS = {'claude': '2.1.311', 'codex': '0.167.2'}
MODELS = runmod.load_config()['eval_models']


def _parsed(fired_skill=None, complete=True):
    return {'fired': [fired_skill] if fired_skill else [], 'complete': complete,
            'reason': '' if complete else 'no-result', 'tool_calls': 0, 'result_text': 'done',
            'transcript': ['assistant: done']}


class Script:
    """Scripted sessions: `fires(cli, skill, case_id, n)` and `passes(...)` decide each run (n from 0)."""

    def __init__(self, fires=None, passes=None, canary=None, limited=()):
        self.fires = fires or (lambda cli, skill, cid, n: cid.startswith('p'))
        self.passes = passes or (lambda cli, skill, cid, n: True)
        self.canary = canary or (lambda cli: True)
        self.limited = set(limited)
        self.versions = dict(VERSIONS)
        self.calls = []
        self.counts = {}

    def run_case(self, cli, case, root=None):
        skill, cid = case['skill'], case['id']
        n = self.counts.get((cli, skill, cid), 0)
        self.counts[(cli, skill, cid)] = n + 1
        self.calls.append((cli, skill, cid))
        record = {'cli': cli, 'cli_version': self.versions[cli], 'model': MODELS[cli], 'case_id': skill + '/' + cid,
                  'trace_lines': [], 'exit': 0, 'seconds': 0.1}
        if (cli, skill, cid) in self.limited:
            record['trace_lines'] = ['{"type":"error","message":"You have hit your usage limit"}']
            record['_parsed'] = _parsed(complete=False)
            return record
        if skill == nightly.CANARY:
            fired = self.canary(cli)
        else:
            fired = self.fires(cli, skill, cid, n)
        record['_parsed'] = _parsed(skill if fired else None)
        record['_pass'] = self.passes(cli, skill, cid, n)
        self.last = record
        return record

    def grade_call(self, prompt):
        count = prompt.count('\n', prompt.index('Expectations:'), prompt.index('Transcript:')) - 2
        ok = self.last.get('_pass', True)
        return json.dumps({'results': [{'index': i, 'pass': ok, 'evidence': 'x'} for i in range(1, count + 1)]})


def _parse(cli, record):
    return record['_parsed']


def _write_skill(root, name, positives=4, negatives=1, execution=1, section='skills'):
    folder = os.path.join(root, section, name)
    os.makedirs(folder)
    with open(os.path.join(folder, 'SKILL.md'), 'w', encoding='utf-8') as handle:
        handle.write('---\nname: %s\ndescription: Use when testing.\n---\n\nBody.\n' % name)
    data = {'version': 1,
            'positive': [{'id': 'p%d' % i, 'prompt': 'do %d' % i} for i in range(1, positives + 1)],
            'negative': [{'id': 'n%d' % i, 'prompt': 'not %d' % i, 'near': 'x'} for i in range(1, negatives + 1)],
            'execution': [{'id': 'e%d' % i, 'prompt': 'run %d' % i, 'fixture': 'none', 'network': [],
                           'expectations': ['does a', 'does b']} for i in range(1, execution + 1)]}
    with open(os.path.join(folder, 'evals.json'), 'w', encoding='utf-8') as handle:
        json.dump(data, handle)
    return folder


class StepTests(unittest.TestCase):
    """`nightly.EvalStep` on a temp catalog with one skill and the canary."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)
        self.folder = _write_skill(self.root, 'demo')
        canary = os.path.join(self.root, '.held', nightly.CANARY)
        os.makedirs(canary)
        shutil.copy(os.path.join(ROOT, '.held', nightly.CANARY, 'evals.json'), canary)
        self.canary = canary
        patcher = mock.patch.object(nightly, 'parse', _parse)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _step(self, script, state, blocker=None, dry_run=False, hash_='h1', versions=VERSIONS, sleep=None):
        out = []
        step = nightly.EvalStep(state, {'demo': (self.folder, hash_)}, dict(versions), dict(MODELS),
                                run_case=script.run_case, grade_call=script.grade_call,
                                blocker=blocker or (lambda cli: None), clock=lambda: NOW, run_id='mac-1',
                                canary_folder=self.canary, dry_run=dry_run, out=out.append, sleep=sleep)
        step.run()
        step.printed = out
        return step

    def _passed_state(self, rate=100):
        state = smod.empty_state()
        evals = schedule.section(state)
        for cli in nightly.CLIS:
            evals.setdefault(nightly.PASSES_KEY, {}).setdefault('demo', {})[cli] = {
                'fire_rate': rate, 'negative_fires': {'n1': 0}, 'execution_passes': {'e1': 3},
                'runs': {'e1': 3}, 'cli_version': '2.1.300', 'model': MODELS[cli], 'at': '2026-11-01T00:00:00Z'}
        return state

    def test_first_clean_run_scores_both_clis_and_records_the_eval(self):
        state = smod.empty_state()
        step = self._step(Script(), state)
        self.assertEqual(step.errors, [])
        self.assertEqual(step.findings, [])
        evals = state['evals']
        for cli in nightly.CLIS:
            result = evals['results']['demo'][cli]
            self.assertEqual(result['fire_rate'], 100)
            self.assertEqual(result['negative_fires'], {'n1': 0})
            self.assertEqual(result['execution_passes'], {'e1': 3})
            self.assertEqual(result['runs'], {'p1': 3, 'p2': 3, 'p3': 3, 'p4': 3, 'n1': 3, 'e1': 3})
            self.assertEqual(result['cli_version'], VERSIONS[cli])
            self.assertEqual(result['model'], MODELS[cli])
            self.assertEqual(result['at'], smod.iso(NOW))
            self.assertTrue(result['passed'])
            self.assertEqual(evals['passes']['demo'][cli], result)
        self.assertEqual(evals['skills']['demo']['hash'], 'h1')
        self.assertNotIn('demo', evals['partial'])
        self.assertNotIn('demo', evals['queue'])
        # 6 cases x 3 runs on each CLI, plus the canary once on each.
        self.assertEqual(step.sessions, 2 * (6 * 3 + 1))
        self.assertTrue(nightly.evals_ok(state, 'demo', 'h1', VERSIONS, MODELS))

    def test_the_canary_runs_first_on_both_clis(self):
        script = Script()
        self._step(script, smod.empty_state())
        self.assertEqual(script.calls[:2], [('claude', nightly.CANARY, 'p1'), ('codex', nightly.CANARY, 'p1')])

    def test_unchanged_skill_starts_no_session(self):
        state = smod.empty_state()
        self._step(Script(), state)
        script = Script()
        step = self._step(script, state)
        self.assertEqual(script.calls, [])
        self.assertIn('evals: no skill is due (EVL-12)', step.printed)

    def test_a_drop_of_25_points_is_not_a_regression(self):
        # 9 of 12 positive runs fire: 75 against a last pass of 100.
        fires = lambda cli, skill, cid, n: cid.startswith('p') and not (cid == 'p4')  # noqa: E731
        state = self._passed_state(100)
        step = self._step(Script(fires=fires), state)
        self.assertEqual(state['evals']['results']['demo']['claude']['fire_rate'], 75)
        self.assertEqual(step.findings, [])
        self.assertTrue(state['evals']['results']['demo']['claude']['passed'])

    def test_a_drop_of_more_than_25_points_is_flagged_with_both_runs(self):
        # 4 of 12 positive runs fire: 33 against 100.
        fires = lambda cli, skill, cid, n: cid.startswith('p') and n == 0 and cli == 'claude' \
            or (cli == 'codex' and cid.startswith('p'))  # noqa: E731
        state = self._passed_state(100)
        step = self._step(Script(fires=fires), state)
        self.assertEqual(state['evals']['results']['demo']['claude']['fire_rate'], 33)
        self.assertEqual([f['subject'] for f in step.findings], ['demo:claude'])
        found = step.findings[0]
        self.assertEqual(found['kind'], 'eval-regression')
        self.assertEqual(fmod.finding_fingerprint(found), fmod.fingerprint('eval-regression', 'demo:claude'))
        self.assertIn('fire-rate', found['evidence'])
        self.assertIn('| last pass | 2026-11-01T00:00:00Z | 100% |', found['evidence'])
        self.assertIn('| this run | %s | 33%% |' % smod.iso(NOW), found['evidence'])
        self.assertIn('2.1.300', found['evidence'])
        self.assertIn(VERSIONS['claude'], found['evidence'])
        self.assertIn(MODELS['claude'], found['evidence'])
        # The baseline stays the last passing run.
        self.assertEqual(state['evals']['passes']['demo']['claude']['fire_rate'], 100)
        self.assertFalse(nightly.evals_ok(state, 'demo', 'h1', VERSIONS, MODELS))

    def test_plugin_evidence_goes_on_claude_regressions_only(self):
        # EVL-9 results ride along on claude regression issues as a second signal (#258).
        fires = lambda cli, skill, cid, n: cid.startswith('p') or cid == 'n1'  # noqa: E731
        state = smod.empty_state()
        state.setdefault('evals', {})['plugin_eval'] = {'demo': {
            'cli_version': '2.1.400', 'at': '2026-12-01T00:00:00Z',
            'cases': {'demo/p1': {'with': 1.0, 'without': 0.25, 'delta': 0.75}}}}
        step = self._step(Script(fires=fires), state)
        flags = {f['subject']: list(state['evals']['results']['demo'][f['subject'].split(':')[1]]['flags'])
                 for f in step.findings}
        nightly.add_plugin_evidence(step.findings, state)
        by_cli = {f['subject']: f for f in step.findings}
        self.assertEqual(sorted(by_cli), ['demo:claude', 'demo:codex'])
        self.assertIn('claude plugin eval', by_cli['demo:claude']['evidence'])
        self.assertIn('- demo/p1: with', by_cli['demo:claude']['evidence'])
        self.assertNotIn('claude plugin eval', by_cli['demo:codex']['evidence'])
        for subject, before in flags.items():
            self.assertEqual(state['evals']['results']['demo'][subject.split(':')[1]]['flags'], before)

    def test_no_or_malformed_plugin_result_adds_no_evidence(self):
        found = nightly.regression_finding('demo', 'claude', {'flags': ['fire-rate']}, None)
        before = found['evidence']
        nightly.add_plugin_evidence([found], smod.empty_state())
        self.assertEqual(found['evidence'], before)
        bad = smod.empty_state()
        bad.setdefault('evals', {})['plugin_eval'] = {'demo': {'cases': ['not', 'a', 'dict']}}
        nightly.add_plugin_evidence([found], bad)
        self.assertEqual(found['evidence'], before)

    def test_a_negative_firing_2_of_3_runs_is_flagged(self):
        fires = lambda cli, skill, cid, n: cid.startswith('p') or (cid == 'n1' and n < 2)  # noqa: E731
        step = self._step(Script(fires=fires), smod.empty_state())
        self.assertEqual(sorted(f['subject'] for f in step.findings), ['demo:claude', 'demo:codex'])
        self.assertTrue(all('negative:n1' in f['evidence'] for f in step.findings))

    def test_a_negative_firing_once_is_not_flagged(self):
        fires = lambda cli, skill, cid, n: cid.startswith('p') or (cid == 'n1' and n == 0)  # noqa: E731
        step = self._step(Script(fires=fires), smod.empty_state())
        self.assertEqual(step.findings, [])

    def test_an_execution_case_failing_2_of_3_runs_is_flagged(self):
        passes = lambda cli, skill, cid, n: not (cli == 'codex' and n >= 1)  # noqa: E731
        state = smod.empty_state()
        step = self._step(Script(passes=passes), state)
        self.assertEqual([f['subject'] for f in step.findings], ['demo:codex'])
        self.assertIn('execution:e1', step.findings[0]['evidence'])
        self.assertEqual(state['evals']['results']['demo']['codex']['execution_fails'], {'e1': 2})

    def test_a_flagged_finding_routes_to_one_iwb_ready_issue(self):
        fires = lambda cli, skill, cid, n: cid.startswith('p') or cid == 'n1'  # noqa: E731
        step = self._step(Script(fires=fires), smod.empty_state())
        item = rmod.route(step.findings[0], ROOT, {}, today=NOW.date())
        self.assertEqual(item['as'], 'issue')
        self.assertEqual(item['labels'], ['freshness'])
        self.assertEqual(item['title'], 'freshness: eval-regression: demo:claude')
        for head in ('## What happened', '## Evidence', '## What to change', '## Files', '## Acceptance'):
            self.assertIn(head, item['body'])
        self.assertNotIn('\u2014', item['body'])
        self.assertNotIn('\u2013', item['body'])

    def test_the_canary_not_firing_on_codex_fails_and_skips_codex(self):
        state = smod.empty_state()
        step = self._step(Script(canary=lambda cli: cli != 'codex'), state)
        self.assertEqual([a['kind'] for a in step.alerts], ['eval-canary'])
        self.assertEqual(step.alerts[0]['subject'], 'zz-canary:codex')
        self.assertTrue(step.errors)
        self.assertFalse(step.canary_clean())
        self.assertIn('claude', state['evals']['results']['demo'])
        self.assertNotIn('codex', state['evals']['results']['demo'])
        self.assertIn('demo', state['evals']['queue'])  # codex still owes its run
        self.assertNotIn('demo', state['evals']['skills'])

    def test_a_held_lock_starts_nothing_and_queues_the_skill(self):
        script = Script()
        state = smod.empty_state()
        step = self._step(script, state, blocker=lambda cli: 'held: work.lock')
        self.assertEqual(script.calls, [])
        self.assertEqual(state['evals']['queue']['demo']['reasons'], ['content'])
        self.assertEqual(step.errors, [])

    def test_a_released_lock_resumes_the_run(self):
        # Held before the canary (the first check) and again after 6 sessions (mid run).
        for held_at in (0, 6):
            script, state, slept = Script(), smod.empty_state(), []

            def blocker(cli, script=script, slept=slept, held_at=held_at):
                return 'held: work.lock' if len(script.calls) == held_at and len(slept) < 3 else None
            step = self._step(script, state, blocker=blocker, sleep=slept.append)
            self.assertEqual(slept, [60, 60, 60], held_at)
            self.assertEqual(step.sessions, 2 * (6 * 3 + 1))
            self.assertNotIn('demo', state['evals']['queue'])
            self.assertIn('evals: waiting for pipeline work: held: work.lock (EVL-15)', step.printed)

    def test_an_exhausted_wait_budget_still_queues_the_skill(self):
        for reason in ('held: tick.lock', 'running: prbot review'):
            script, state, slept = Script(), smod.empty_state(), []
            self._step(script, state, blocker=lambda cli: reason, sleep=slept.append)
            self.assertEqual(sum(slept), 2 * 60 * 60)
            self.assertEqual(script.calls, [])
            self.assertEqual(state['evals']['queue']['demo']['blocked'], {cli: reason for cli in nightly.CLIS})

    def test_no_session_starts_while_the_lock_is_held(self):
        script, state, slept, held = Script(), smod.empty_state(), [], []
        real = script.run_case

        def run_case(cli, case, root=None):
            self.assertFalse(held[-1], 'a session started while the lock was held')
            return real(cli, case, root)
        script.run_case = run_case

        def blocker(cli):
            # Every other session finds the lock held for one poll; after 10 sessions it stays held.
            n = len(script.calls)
            held.append(n >= 10 or (n % 2 == 0 and len(slept) <= n // 2))
            return 'held: work.lock' if held[-1] else None
        self._step(script, state, blocker=blocker, sleep=slept.append)
        self.assertEqual(len(script.calls), 10)
        self.assertEqual(sum(slept), 2 * 60 * 60)  # one budget for the whole run
        self.assertIn('demo', state['evals']['queue'])

    def test_a_cap_or_backoff_does_not_wait(self):
        for reason in ('cap: claude reached 120 sessions today', 'backoff: claude until 2026-12-27T01:00:00Z'):
            slept = []
            self._step(Script(), smod.empty_state(), blocker=lambda cli: reason if cli else None,
                       sleep=slept.append)
            self.assertEqual(slept, [], reason)

    def test_a_lock_taken_mid_run_stops_and_the_next_run_resumes(self):
        script = Script()
        state = smod.empty_state()
        started = []

        def blocker(cli):
            if cli is None and len(script.calls) >= 6:
                return 'held: tick.lock'
            started.append(cli)
            return None
        self._step(script, state, blocker=blocker)
        self.assertEqual(len(script.calls), 6)
        self.assertIn('demo', state['evals']['partial'])
        self.assertIn('demo', state['evals']['queue'])
        self._step(script, state)
        # No case ran more than 3 times on one CLI across the two runs (EVL-13).
        per_case = {k: v for k, v in script.counts.items() if k[1] == 'demo'}
        self.assertEqual(set(per_case.values()), {3})
        self.assertTrue(state['evals']['results']['demo']['codex']['passed'])
        self.assertNotIn('demo', state['evals']['partial'])

    def test_a_usage_limit_backs_the_cli_off_and_is_not_a_score(self):
        script = Script(limited={('codex', 'demo', 'p1')})
        state = smod.empty_state()
        step = self._step(script, state)
        self.assertIn('codex', state['evals']['backoff'])
        self.assertEqual(state['evals']['backoff']['codex']['hours'], 1)
        self.assertNotIn('codex', state['evals']['results']['demo'])
        self.assertIn('demo', state['evals']['queue'])
        self.assertEqual(step.alerts, [])
        # The limited session was not a run of the case: all 3 runs are left after the backoff.
        trigger = state['evals']['partial']['demo']['trigger']
        self.assertEqual(schedule.case_runs_left(state, 'demo', 'codex:p1', trigger), 3)
        self.assertEqual(state['evals']['partial']['demo']['outcomes']['codex']['p1'], [])

    def test_a_canary_that_cannot_start_raises_the_alert(self):
        script = Script()
        real = script.run_case

        def run_case(cli, case, root=None):
            if cli == 'claude' and case['skill'] == nightly.CANARY:
                raise nightly.execute.ExecuteError('claude is not on the configured PATH')
            return real(cli, case, root)
        script.run_case = run_case
        state = smod.empty_state()
        step = self._step(script, state)
        self.assertEqual([a['subject'] for a in step.alerts], ['zz-canary:claude'])
        self.assertTrue(step.errors)
        self.assertNotIn('claude', state['evals']['results']['demo'])

    def test_a_first_score_below_the_pass_bar_is_flagged(self):
        fires = lambda cli, skill, cid, n: cid == 'p1'  # noqa: E731
        step = self._step(Script(fires=fires), smod.empty_state())
        self.assertEqual(sorted(f['subject'] for f in step.findings), ['demo:claude', 'demo:codex'])
        self.assertIn('below-pass-bar', step.findings[0]['evidence'])

    def test_a_score_below_the_pass_bar_after_a_pass_is_flagged(self):
        # 5 of 12 positive runs fire (42) after a pass of 60: an 18-point drop, but below the bar.
        fires = lambda cli, skill, cid, n: (cid in ('p1', 'p2') and n < 2) or (cid == 'p3' and n == 0)  # noqa: E731
        state = self._passed_state(60)
        step = self._step(Script(fires=fires), state)
        self.assertEqual(state['evals']['results']['demo']['claude']['fire_rate'], 42)
        self.assertEqual(len(step.findings), 2)
        self.assertTrue(all('Flags: below-pass-bar' in f['evidence'] for f in step.findings))

    def test_a_cap_on_one_cli_leaves_the_other_running(self):
        script = Script()
        state = smod.empty_state()
        step = self._step(script, state, blocker=lambda cli: 'cap: codex reached 40' if cli == 'codex' else None)
        self.assertIn('claude', state['evals']['results']['demo'])
        self.assertNotIn('codex', state['evals']['results']['demo'])
        self.assertFalse(any(c[0] == 'codex' for c in script.calls))
        self.assertEqual(step.alerts, [])

    def test_dry_run_starts_nothing_and_changes_no_counter(self):
        script = Script()
        state = smod.empty_state()
        before = copy.deepcopy(state)
        step = self._step(script, state, dry_run=True)
        self.assertEqual(script.calls, [])
        self.assertEqual(state, before)
        self.assertIn('evals: would run demo on claude: 18 sessions (content)', step.printed)
        self.assertTrue(any('none started (dry run)' in line for line in step.printed))

    def test_evals_ok_needs_the_current_version_model_and_content(self):
        state = smod.empty_state()
        self._step(Script(), state)
        self.assertTrue(nightly.evals_ok(state, 'demo', 'h1', VERSIONS, MODELS))
        self.assertFalse(nightly.evals_ok(state, 'demo', 'h2', VERSIONS, MODELS))
        self.assertFalse(nightly.evals_ok(state, 'demo', 'h1', dict(VERSIONS, codex='0.170.0'), MODELS))
        self.assertFalse(nightly.evals_ok(state, 'demo', 'h1', VERSIONS, dict(MODELS, claude='other')))
        self.assertFalse(nightly.evals_ok(state, 'other', 'h1', VERSIONS, MODELS))

    def test_a_trigger_seen_again_keeps_the_last_score(self):
        state = smod.empty_state()
        self._step(Script(), state)
        first = copy.deepcopy(state['evals']['results'])
        state['evals']['skills'].pop('demo')  # due again, but its runs for this trigger are used up
        script = Script()
        self._step(script, state)
        self.assertEqual([c for c in script.calls if c[1] == 'demo'], [])
        self.assertEqual(state['evals']['results'], first)

    def test_a_cli_version_change_triggers_a_new_run(self):
        state = smod.empty_state()
        self._step(Script(), state)
        script = Script()
        self._step(script, state, versions=dict(VERSIONS, codex='0.170.0'))
        self.assertTrue(script.calls)


class FakeEvals:
    """`Deps.evals` for the runner: a scripted executor and no pipeline lock."""

    def __init__(self, script, blocked=None):
        self.script = script
        self.blocked = blocked
        self.grade_call = script.grade_call
        self.version_reads = 0

    def versions(self):
        self.version_reads += 1
        return dict(VERSIONS)

    def run_case(self, cli, case, root):
        return self.script.run_case(cli, case, root)

    def blocker(self, now, state, cli):
        return self.blocked


class PluginFakeEvals(FakeEvals):
    """FakeEvals with `claude plugin eval` access (EVL-9)."""

    def __init__(self, script, blocked=None, need=4, config=None):
        super().__init__(script, blocked)
        self.need = need
        self.config = config or runmod.load_config()
        self.plugin_calls = []

    def plugin_sessions(self, skill, root):
        return self.need

    def plugin_eval(self, skill, root):
        self.plugin_calls.append(skill)
        return {'available': True, 'cli_version': VERSIONS['claude'], 'notes': [], 'errors': {}, 'sessions': self.need,
                'skills': {skill: {'cases': {'%s/p1' % skill: {'with': 1.0, 'without': 0.5, 'delta': 0.5}},
                                   'skipped': {}, 'sessions': self.need}}}


class RegressionOpenFails(trun.FakeGitHub):
    """FakeGitHub where opening an `eval-regression` issue fails."""

    def __call__(self, method, path, body):
        if method == 'POST' and path.endswith('/issues') \
                and (body or {}).get('title', '').startswith('freshness: eval-regression'):
            self.requests.append((method, path, body))
            return 500, {'message': 'boom'}
        return super().__call__(method, path, body)


def _baseline_state(only=None, rate=100):
    """A state where every delivered skill was evaluated on the current inputs, except `only`."""
    state = smod.empty_state()
    evals = schedule.section(state)
    for name in sorted(os.listdir(os.path.join(ROOT, 'skills'))):
        folder = os.path.join(ROOT, 'skills', name)
        if not os.path.isfile(os.path.join(folder, 'evals.json')):
            continue
        if name != only:
            schedule.record_eval(state, name, age.content_hash(folder), VERSIONS, MODELS, NOW)
        for cli in nightly.CLIS:
            evals.setdefault('passes', {}).setdefault(name, {})[cli] = {
                'fire_rate': rate, 'negative_fires': {}, 'execution_passes': {}, 'runs': {},
                'cli_version': '2.1.300', 'model': MODELS[cli], 'at': '2026-11-01T00:00:00Z'}
    return state


class RunnerTests(unittest.TestCase):
    """The eval step inside `freshness.run` (fake GitHub, fake executor)."""

    SKILL = 'review-change'

    def setUp(self):
        patcher = mock.patch.object(nightly, 'parse', _parse)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, half, fake, script, dry_run=False, config=None, blocked=None):
        evals = FakeEvals(script, blocked)
        deps = trun._deps(fake, half, cli_run=trun.FakeCli(), evals=evals)
        job = runmod.Run(half, deps, root=ROOT, config=config, dry_run=dry_run)
        ok = job.execute()
        return ok, job, evals

    def _low_fire(self):
        skill = self.SKILL
        return lambda cli, s, cid, n: cid.startswith('p') and (s != skill or cli != 'claude' or n == 0 and cid == 'p1')

    def test_the_mac_half_waits_with_the_injected_sleep(self):
        slept = []
        fake = trun.FakeGitHub(_baseline_state(only=self.SKILL))
        deps = trun._deps(fake, 'mac', cli_run=trun.FakeCli(), evals=FakeEvals(Script(), 'held: work.lock'),
                          sleep=slept.append)
        runmod.Run('mac', deps, root=ROOT).execute()
        self.assertEqual(sum(slept), nightly.WAIT_BUDGET_SECONDS)

    def test_a_regression_opens_one_issue_and_a_second_run_updates_it(self):
        fake = trun.FakeGitHub(_baseline_state(only=self.SKILL))
        ok, job, _ = self._run('mac', fake, Script(fires=self._low_fire()))
        title = 'freshness: eval-regression: %s:claude' % self.SKILL
        self.assertEqual(trun._opened_titles(fake).count(title), 1, trun._opened_titles(fake))
        self.assertTrue(ok, job.errors)
        written = fake.written_state()
        self.assertIn('claude', written['evals']['results'][self.SKILL])
        # The skill changed again (a new trigger) and still regresses: the open issue gets a comment.
        state = copy.deepcopy(written)
        state['evals']['skills'].pop(self.SKILL)
        state['evals']['runs'].pop(self.SKILL)  # as if its content hash had changed
        fp = fmod.fingerprint('eval-regression', '%s:claude' % self.SKILL)
        item = trun._item(900, 'eval-regression', '%s:claude' % self.SKILL)
        fake2 = trun.FakeGitHub(state, items=[item])
        fires = lambda cli, s, cid, n: cid.startswith('p') and (s != self.SKILL or cli != 'claude')  # noqa: E731
        ok, job, _ = self._run('mac', fake2, Script(fires=fires))
        self.assertNotIn(title, trun._opened_titles(fake2))
        comments = [b for m, p, b in fake2.requests if m == 'POST' and p.endswith('/issues/900/comments')]
        self.assertEqual(len(comments), 1)
        self.assertIn('Evidence changed', comments[0]['body'])
        self.assertIn(fp, fake2.written_state()['findings'])

    def _capped(self, state):
        """`state` with today's issue cap (3 until the pipeline is proven) already used up."""
        state = copy.deepcopy(state)
        state['issues'] = {'day': smod.day_of(NOW), 'opened': runmod.UNPROVEN_ISSUES_PER_DAY, 'storm_issue': None}
        return state

    def _unproven(self):
        return dict(runmod.load_config(), pipeline_proven=False)

    def test_a_regression_folded_by_the_cap_is_raised_again_the_next_run(self):
        """Issue #310: the eval is recorded as done, so a folded regression is parked, not lost."""
        title = 'freshness: eval-regression: %s:claude' % self.SKILL
        fp = fmod.fingerprint('eval-regression', '%s:claude' % self.SKILL)
        fake = trun.FakeGitHub(self._capped(_baseline_state(only=self.SKILL)))
        ok, job, _ = self._run('mac', fake, Script(fires=self._low_fire()), config=self._unproven())
        self.assertTrue(ok, job.errors)
        self.assertNotIn(title, trun._opened_titles(fake))
        storms = [b['body'] for m, p, b in fake.requests if m == 'POST' and p.endswith('/issues')
                  and b['title'].startswith('freshness-alert: storm:')]
        self.assertEqual(len(storms), 1)
        self.assertIn(title, storms[0])
        written = fake.written_state()
        parked = written['evals'][nightly.FOLDED_KEY][fp]
        self.assertIn('Flags: ', parked['finding']['evidence'])
        self.assertEqual(parked['at'], written['evals']['results'][self.SKILL]['claude']['at'])
        self.assertIn(self.SKILL, written['evals']['skills'], 'the eval itself is still recorded as done')

        # Next day: the skill is not due, yet the parked regression opens its issue with the evidence.
        state = copy.deepcopy(written)
        state['issues'] = {'day': '', 'opened': 0, 'storm_issue': None}
        fake2 = trun.FakeGitHub(state)
        script = Script()
        ok, job, _ = self._run('mac', fake2, script, config=self._unproven())
        self.assertTrue(ok, job.errors)
        self.assertFalse([c for c in script.calls if c[1] == self.SKILL], 'no eval session was needed')
        bodies = [b['body'] for m, p, b in fake2.requests if m == 'POST' and p.endswith('/issues')
                  and b['title'] == title]
        self.assertEqual(len(bodies), 1)
        self.assertIn(parked['finding']['evidence'], bodies[0])
        self.assertEqual(fake2.written_state()['evals'].get(nightly.FOLDED_KEY), {})

    def test_a_regression_folded_again_stays_parked(self):
        fp = fmod.fingerprint('eval-regression', '%s:claude' % self.SKILL)
        fake = trun.FakeGitHub(self._capped(_baseline_state(only=self.SKILL)))
        self._run('mac', fake, Script(fires=self._low_fire()), config=self._unproven())
        fake2 = trun.FakeGitHub(self._capped(fake.written_state()))
        ok, job, _ = self._run('mac', fake2, Script(), config=self._unproven())
        self.assertTrue(ok, job.errors)
        self.assertIn(fp, fake2.written_state()['evals'][nightly.FOLDED_KEY])

    def test_a_parked_regression_replaced_by_a_newer_score_is_dropped(self):
        title = 'freshness: eval-regression: %s:claude' % self.SKILL
        fake = trun.FakeGitHub(self._capped(_baseline_state(only=self.SKILL)))
        self._run('mac', fake, Script(fires=self._low_fire()), config=self._unproven())
        state = copy.deepcopy(fake.written_state())
        state['issues'] = {'day': '', 'opened': 0, 'storm_issue': None}
        state['evals']['results'][self.SKILL]['claude'].update(at='2026-11-19T00:00:00Z', flags=[], passed=True)
        fake2 = trun.FakeGitHub(state)
        ok, job, _ = self._run('mac', fake2, Script(), config=self._unproven())
        self.assertTrue(ok, job.errors)
        self.assertNotIn(title, trun._opened_titles(fake2))
        self.assertEqual(fake2.written_state()['evals'].get(nightly.FOLDED_KEY), {})

    def test_a_reraised_regression_whose_issue_fails_to_open_stays_parked(self):
        fp = fmod.fingerprint('eval-regression', '%s:claude' % self.SKILL)
        fake = trun.FakeGitHub(self._capped(_baseline_state(only=self.SKILL)))
        self._run('mac', fake, Script(fires=self._low_fire()), config=self._unproven())
        parked = fake.written_state()['evals'][nightly.FOLDED_KEY][fp]
        state = copy.deepcopy(fake.written_state())
        state['issues'] = {'day': '', 'opened': 0, 'storm_issue': None}
        fake2 = RegressionOpenFails(state)
        ok, _job, _ = self._run('mac', fake2, Script(), config=self._unproven())
        self.assertFalse(ok)
        self.assertEqual(fake2.written_state()['evals'][nightly.FOLDED_KEY][fp], parked)

    def test_a_new_regression_whose_issue_fails_to_open_is_parked(self):
        fp = fmod.fingerprint('eval-regression', '%s:claude' % self.SKILL)
        fake = RegressionOpenFails(_baseline_state(only=self.SKILL))
        ok, _job, _ = self._run('mac', fake, Script(fires=self._low_fire()), config=self._unproven())
        self.assertFalse(ok)
        written = fake.written_state()
        self.assertEqual(written['evals'][nightly.FOLDED_KEY][fp]['at'],
                         written['evals']['results'][self.SKILL]['claude']['at'])

    def test_a_newer_regression_beats_an_older_parked_one_when_its_issue_fails(self):
        fp = fmod.fingerprint('eval-regression', '%s:claude' % self.SKILL)
        state = _baseline_state(only=self.SKILL)
        old = {'kind': 'eval-regression', 'skill': self.SKILL, 'subject': '%s:claude' % self.SKILL,
               'file': None, 'line': None, 'evidence': 'old', 'fix': None}
        schedule.section(state)[nightly.FOLDED_KEY] = {fp: {'finding': old, 'at': '2000-01-01T00:00:00Z'}}
        fake = RegressionOpenFails(state)
        ok, _job, _ = self._run('mac', fake, Script(fires=self._low_fire()), config=self._unproven())
        self.assertFalse(ok)
        written = fake.written_state()
        self.assertEqual(written['evals'][nightly.FOLDED_KEY][fp]['at'],
                         written['evals']['results'][self.SKILL]['claude']['at'])
        self.assertNotEqual(written['evals'][nightly.FOLDED_KEY][fp]['finding']['evidence'], 'old')

    def test_a_failed_check_leaves_the_parked_regression_parked(self):
        fp = fmod.fingerprint('eval-regression', '%s:claude' % self.SKILL)
        fake = trun.FakeGitHub(self._capped(_baseline_state(only=self.SKILL)))
        self._run('mac', fake, Script(fires=self._low_fire()), config=self._unproven())
        state = copy.deepcopy(fake.written_state())
        state['issues'] = {'day': '', 'opened': 0, 'storm_issue': None}
        parked = state['evals'][nightly.FOLDED_KEY][fp]
        fake2 = trun.FakeGitHub(state)

        def broken(job):
            raise RuntimeError('boom')

        with mock.patch.object(runmod.Run, 'mac_checks', broken):
            self._run('mac', fake2, Script(), config=self._unproven())
        self.assertNotIn('freshness: eval-regression: %s:claude' % self.SKILL, trun._opened_titles(fake2))
        self.assertEqual(fake2.written_state()['evals'][nightly.FOLDED_KEY][fp], parked)

    def test_a_dry_run_keeps_the_parked_regression(self):
        fake = trun.FakeGitHub(self._capped(_baseline_state(only=self.SKILL)))
        self._run('mac', fake, Script(fires=self._low_fire()), config=self._unproven())
        state = copy.deepcopy(fake.written_state())
        state['issues'] = {'day': '', 'opened': 0, 'storm_issue': None}
        fake2 = trun.FakeGitHub(state)
        out = io.StringIO()
        deps = trun._deps(fake2, 'mac', cli_run=trun.FakeCli(), evals=FakeEvals(Script()), out=out)
        job = runmod.Run('mac', deps, root=ROOT, config=self._unproven(), dry_run=True)
        job.execute()
        self.assertEqual([r for r in fake2.requests if r[0] != 'GET'], [])
        self.assertEqual(job.state['evals'][nightly.FOLDED_KEY], state['evals'][nightly.FOLDED_KEY])
        self.assertIn('freshness: eval-regression: %s:claude' % self.SKILL, out.getvalue())

    def test_a_parked_regression_of_changed_content_is_dropped(self):
        title = 'freshness: eval-regression: %s:claude' % self.SKILL
        fake = trun.FakeGitHub(self._capped(_baseline_state(only=self.SKILL)))
        self._run('mac', fake, Script(fires=self._low_fire()), config=self._unproven())
        state = copy.deepcopy(fake.written_state())
        state['issues'] = {'day': '', 'opened': 0, 'storm_issue': None}
        state['evals']['results'][self.SKILL]['claude']['hash'] = 'f' * 64  # scored on older content
        fake2 = trun.FakeGitHub(state)
        ok, job, _ = self._run('mac', fake2, Script(), blocked='held: work.lock', config=self._unproven())
        self.assertTrue(ok, job.errors)
        self.assertNotIn(title, trun._opened_titles(fake2))
        self.assertEqual(fake2.written_state()['evals'].get(nightly.FOLDED_KEY), {})

    def test_a_regression_within_the_cap_is_not_parked(self):
        fake = trun.FakeGitHub(_baseline_state(only=self.SKILL))
        self._run('mac', fake, Script(fires=self._low_fire()), config=self._unproven())
        self.assertIn('freshness: eval-regression: %s:claude' % self.SKILL, trun._opened_titles(fake))
        self.assertFalse(fake.written_state()['evals'].get(nightly.FOLDED_KEY))

    def _plugin_run(self, fake, script, dry_run=False, need=4, config=None):
        evals = PluginFakeEvals(script, need=need, config=config)
        out = io.StringIO()
        deps = trun._deps(fake, 'mac', cli_run=trun.FakeCli(), evals=evals, out=out)
        job = runmod.Run('mac', deps, root=ROOT, dry_run=dry_run)
        ok = job.execute()
        return ok, job, evals, out.getvalue()

    def test_plugin_eval_runs_after_the_trigger_evals_and_its_delta_reaches_the_issue(self):
        fake = trun.FakeGitHub(_baseline_state(only=self.SKILL))
        script = Script(fires=self._low_fire())
        ok, job, evals, _out = self._plugin_run(fake, script)
        self.assertTrue(ok, job.errors)
        self.assertEqual(evals.plugin_calls, [self.SKILL])
        written = fake.written_state()
        self.assertIn('%s/p1' % self.SKILL, written['evals']['plugin_eval'][self.SKILL]['cases'])
        trigger_sessions = sum(1 for call in script.calls if call[0] == 'claude')
        self.assertEqual(schedule.sessions_started(written, 'claude', NOW), trigger_sessions + 4)
        bodies = [b['body'] for m, p, b in fake.requests if m == 'POST' and p.endswith('/issues')
                  and b['title'] == 'freshness: eval-regression: %s:claude' % self.SKILL]
        self.assertEqual(len(bodies), 1)
        self.assertIn('- %s/p1: with' % self.SKILL, bodies[0])

    def test_plugin_eval_never_exceeds_the_claude_cap(self):
        fake = trun.FakeGitHub(_baseline_state(only=self.SKILL))
        ok, job, evals, out = self._plugin_run(fake, Script(), need=10 ** 6)
        self.assertTrue(ok, job.errors)
        self.assertEqual(evals.plugin_calls, [])
        self.assertIn('plugin-eval: %s skipped' % self.SKILL, out)
        self.assertNotIn('plugin_eval', fake.written_state()['evals'])

    def test_a_plugin_eval_crash_still_routes_the_regression(self):
        fake = trun.FakeGitHub(_baseline_state(only=self.SKILL))
        evals = PluginFakeEvals(Script(fires=self._low_fire()))
        evals.plugin_eval = mock.Mock(side_effect=RuntimeError('boom'))
        out = io.StringIO()
        deps = trun._deps(fake, 'mac', cli_run=trun.FakeCli(), evals=evals, out=out)
        job = runmod.Run('mac', deps, root=ROOT)
        self.assertTrue(job.execute(), job.errors)
        self.assertIn('plugin-eval: stopped: RuntimeError', out.getvalue())
        self.assertIn('freshness: eval-regression: %s:claude' % self.SKILL, trun._opened_titles(fake))

    def test_dry_run_starts_no_plugin_eval(self):
        fake = trun.FakeGitHub(_baseline_state(only=self.SKILL))
        _ok, _job, evals, _out = self._plugin_run(fake, Script(), dry_run=True)
        self.assertEqual(evals.plugin_calls, [])

    def test_the_canary_not_firing_on_codex_fails_the_run_with_one_alert(self):
        fake = trun.FakeGitHub(_baseline_state(only=self.SKILL))
        ok, job, _ = self._run('mac', fake, Script(canary=lambda cli: cli == 'claude'))
        self.assertFalse(ok)
        titles = [t for t in trun._opened_titles(fake) if t.startswith('freshness-alert: eval-canary')]
        self.assertEqual(titles, ['freshness-alert: eval-canary: zz-canary:codex'])
        self.assertEqual(fake.written_state()['heartbeats']['mac']['result'], 'failed')

    def test_mac_records_evals_ok_from_m6(self):
        fake = trun.FakeGitHub(_baseline_state(only=self.SKILL))
        ok, job, _ = self._run('mac', fake, Script())
        self.assertTrue(ok, job.errors)
        results = fake.written_state()['results']
        self.assertIs(results[self.SKILL]['evals_ok'], True)
        # The others were evaluated (record_eval) but have no passing latest score.
        self.assertIs(results['cross-review']['evals_ok'], False)

    def test_mac_before_m6_records_no_evals_ok(self):
        fake = trun.FakeGitHub(_baseline_state(only=self.SKILL))
        config = dict(runmod.load_config(), milestone='M5')
        self._run('mac', fake, Script(), config=config)
        self.assertNotIn('evals_ok', fake.written_state()['results'][self.SKILL])

    def test_actions_half_never_starts_an_eval(self):
        script = Script()
        fake = trun.FakeGitHub()
        _ok, job, evals = self._run('actions', fake, script)
        self.assertEqual(script.calls, [])
        self.assertEqual(evals.version_reads, 0)
        self.assertNotIn('evals', job.calls)

    def test_actions_half_requires_evals_to_advance_from_m6(self):
        for milestone, want in (('M5', False), ('M6', True)):
            fake = trun.FakeGitHub()
            config = dict(runmod.load_config(), milestone=milestone)
            with mock.patch.object(age, 'advance_actions', return_value=[]) as advance:
                self._run('actions', fake, Script(), config=config)
            self.assertTrue(advance.called, milestone)
            self.assertIs(advance.call_args[1]['evals_required'], want, milestone)

    def test_dry_run_starts_no_session_and_writes_nothing(self):
        script = Script()
        fake = trun.FakeGitHub(_baseline_state(only=self.SKILL))
        out = io.StringIO()
        evals = FakeEvals(script)
        deps = trun._deps(fake, 'mac', cli_run=trun.FakeCli(), evals=evals, out=out)
        runmod.Run('mac', deps, root=ROOT, dry_run=True).execute()
        self.assertEqual(script.calls, [])
        self.assertEqual([r for r in fake.requests if r[0] != 'GET'], [])
        self.assertIn('evals: would run %s on claude' % self.SKILL, out.getvalue())

    def test_a_held_lock_queues_the_due_skill(self):
        script = Script()
        fake = trun.FakeGitHub(_baseline_state(only=self.SKILL))
        ok, job, _ = self._run('mac', fake, script, blocked='held: work.lock')
        self.assertTrue(ok, job.errors)
        self.assertEqual(script.calls, [])
        self.assertIn(self.SKILL, fake.written_state()['evals']['queue'])

    def test_no_eval_access_runs_no_eval_step(self):
        fake = trun.FakeGitHub()
        ok, job, _ = trun._execute('mac', fake, cli_run=trun.FakeCli())
        self.assertTrue(ok, job.errors)
        self.assertNotIn('evals', job.calls)
        self.assertFalse(any(e.get('evals_ok') for e in fake.written_state()['results'].values()))


class QueueBlockerTest(unittest.TestCase):
    """A queued skill records and prints what blocked each CLI that has not scored it (#325)."""

    setUp = StepTests.setUp
    _step = StepTests._step

    def _blocked(self, state):
        return state['evals']['queue']['demo'].get('blocked')

    def test_a_cap_is_recorded_for_the_capped_cli_only(self):
        state = smod.empty_state()
        cap = 'cap: codex reached 120 sessions today'
        step = self._step(Script(), state, blocker=lambda cli: cap if cli == 'codex' else None)
        self.assertEqual(self._blocked(state), {'codex': cap})
        self.assertIn('evals: demo queued: codex: ' + cap, step.printed)

    def test_a_canary_that_did_not_fire_is_recorded(self):
        state = smod.empty_state()
        self._step(Script(canary=lambda cli: cli != 'codex'), state)
        self.assertEqual(self._blocked(state), {'codex': 'canary did not fire'})

    def test_a_usage_limit_on_a_case_or_the_canary_is_recorded(self):
        for skill in ('demo', nightly.CANARY):
            state = smod.empty_state()
            self._step(Script(limited={('codex', skill, 'p1')}), state)
            self.assertEqual(self._blocked(state), {'codex': 'usage limit'}, skill)

    def test_a_lock_before_the_start_is_recorded_for_each_unscored_cli(self):
        state = smod.empty_state()
        self._step(Script(), state, blocker=lambda cli: 'held: work.lock')
        self.assertEqual(self._blocked(state), {cli: 'held: work.lock' for cli in nightly.CLIS})
        state = smod.empty_state()
        self._step(Script(), state, blocker=lambda cli: 'cap' if cli == 'claude' else None)
        self._step(Script(), state, blocker=lambda cli: 'held: tick.lock')
        self.assertEqual(self._blocked(state), {'claude': 'held: tick.lock'})

    def test_a_lock_mid_run_keeps_the_earlier_blocker_of_the_other_cli(self):
        state = smod.empty_state()
        script = Script(canary=lambda cli: cli != 'codex')
        self._step(script, state,
                   blocker=lambda cli: 'held: tick.lock' if cli is None and len(script.calls) >= 6 else None)
        self.assertEqual(self._blocked(state), {'claude': 'held: tick.lock', 'codex': 'canary did not fire'})

    def test_a_failed_session_is_recorded_without_the_error_text(self):
        for skill, expected in ((nightly.CANARY, 'canary session failed'), ('demo', 'session failed')):
            script = Script()
            real = script.run_case

            def run_case(cli, case, root=None):
                if cli == 'claude' and case['skill'] == skill:
                    raise nightly.execute.ExecuteError('cannot read /private/place')
                return real(cli, case, root)
            script.run_case = run_case
            state = smod.empty_state()
            step = self._step(script, state)
            self.assertEqual(self._blocked(state), {'claude': expected})
            alert = schedule.queue_alerts(state, NOW + datetime.timedelta(days=3))[0]
            self.assertNotIn('/private/place', json.dumps([state['evals']['queue'], alert, step.printed]))

    def test_unreadable_cases_replace_the_blocker_of_a_queued_skill(self):
        state = smod.empty_state()
        self._step(Script(), state, blocker=lambda cli: 'held: work.lock')
        os.remove(os.path.join(self.folder, 'evals.json'))
        self._step(Script(), state)
        self.assertEqual(self._blocked(state), {cli: 'no readable evals.json' for cli in nightly.CLIS})


    def test_unreadable_cases_of_a_partly_scored_skill_block_only_the_unscored_cli(self):
        state = smod.empty_state()
        self._step(Script(), state, blocker=lambda cli: 'cap' if cli == 'claude' else None)
        self.assertEqual(state['evals']['partial']['demo']['scored'], ['codex'])
        os.remove(os.path.join(self.folder, 'evals.json'))
        step = self._step(Script(), state)
        self.assertEqual(self._blocked(state), {'claude': 'no readable evals.json'})
        self.assertIn('evals: demo queued: claude: no readable evals.json', step.printed)
        self.assertEqual(state['evals']['partial']['demo']['scored'], ['codex'])


class PartialProgressTest(unittest.TestCase):
    """A skill Codex finished while Claude was capped keeps that progress (#325)."""

    setUp = StepTests.setUp
    _step = StepTests._step

    CASES = 6 * 3

    def _capped(self, cli_blocked='claude'):
        state = smod.empty_state()
        self._step(Script(), state, blocker=lambda cli: 'cap' if cli == cli_blocked else None)
        self.assertEqual(state['evals']['partial']['demo']['scored'], ['codex'])
        return state

    def _case_calls(self, script, cli):
        return len([c for c in script.calls if c[0] == cli and c[1] == 'demo'])

    def _new_claude(self, state, **kwargs):
        script = Script()
        script.versions['claude'] = '2.1.999'
        step = self._step(script, state, versions=script.versions, **kwargs)
        self.assertEqual(step.errors, [])
        return script, step

    def test_a_claude_version_change_does_not_rerun_codex(self):
        state = self._capped()
        codex = copy.deepcopy(state['evals']['results']['demo']['codex'])
        script, _step = self._new_claude(state)
        self.assertEqual(self._case_calls(script, 'codex'), 0)
        self.assertIn(('codex', nightly.CANARY, 'p1'), script.calls)
        self.assertEqual(self._case_calls(script, 'claude'), self.CASES)
        self.assertEqual(state['evals']['results']['demo']['codex'], codex)
        self.assertNotIn('demo', state['evals']['queue'])
        self.assertNotIn('demo', state['evals']['partial'])
        self.assertEqual(state['evals']['skills']['demo']['cli']['claude'], '2.1.999')

    def test_unfinished_codex_outcomes_are_kept(self):
        state = smod.empty_state()
        script = Script()
        # Two canaries, then 5 Codex case runs before Codex is capped too.
        self._step(script, state, blocker=lambda cli: 'cap' if cli == 'claude' and script.calls
                   or cli == 'codex' and len(script.calls) >= 6 else None)
        done = self._case_calls(script, 'codex')
        self.assertTrue(0 < done < self.CASES)
        script, _step = self._new_claude(state)
        self.assertEqual(self._case_calls(script, 'codex'), self.CASES - done)

    def test_a_dry_run_plans_no_codex_sessions(self):
        state = self._capped()
        before = copy.deepcopy(state)
        _script, step = self._new_claude(state, dry_run=True)
        self.assertTrue(any('demo on codex: 0 sessions' in line for line in step.printed))
        self.assertTrue(any('demo on claude: %d sessions' % self.CASES in line for line in step.printed))
        self.assertEqual(state, before)

    def test_a_content_change_reruns_both_clis(self):
        state = self._capped()
        script = Script()
        self._step(script, state, hash_='h2')
        for cli in nightly.CLIS:
            self.assertEqual(self._case_calls(script, cli), self.CASES)
            self.assertEqual(state['evals']['results']['demo'][cli]['hash'], 'h2')

    def test_an_upstream_hit_reruns_both_clis(self):
        state = self._capped()
        script = Script()
        step = nightly.EvalStep(state, {'demo': (self.folder, 'h1')}, dict(VERSIONS), dict(MODELS),
                                run_case=script.run_case, grade_call=script.grade_call,
                                blocker=lambda cli: None, clock=lambda: NOW, run_id='mac-2',
                                canary_folder=self.canary, upstream_hits={'demo': ['fp1']})
        step.run()
        for cli in nightly.CLIS:
            self.assertEqual(self._case_calls(script, cli), self.CASES)

    def test_an_upstream_hit_behind_a_lock_still_reruns_both_clis(self):
        state = self._capped()
        script = Script()
        step = nightly.EvalStep(state, {'demo': (self.folder, 'h1')}, dict(VERSIONS), dict(MODELS),
                                run_case=script.run_case, grade_call=script.grade_call,
                                blocker=lambda cli: 'held: work.lock', clock=lambda: NOW, run_id='mac-2',
                                canary_folder=self.canary, upstream_hits={'demo': ['fp1']})
        step.run()
        self.assertEqual(script.calls, [])
        # The finding is not named again, and Claude was upgraded in the meantime.
        script, _step = self._new_claude(state)
        for cli in nightly.CLIS:
            self.assertEqual(self._case_calls(script, cli), self.CASES)

    def test_an_upstream_hit_behind_a_lock_reruns_a_completed_skill(self):
        state = smod.empty_state()
        self._step(Script(), state)
        self.assertNotIn('demo', state['evals']['partial'])
        script = Script()
        step = nightly.EvalStep(state, {'demo': (self.folder, 'h1')}, dict(VERSIONS), dict(MODELS),
                                run_case=script.run_case, grade_call=script.grade_call,
                                blocker=lambda cli: 'held: work.lock', clock=lambda: NOW, run_id='mac-2',
                                canary_folder=self.canary, upstream_hits={'demo': ['fp1']})
        step.run()
        self.assertEqual(script.calls, [])
        script = Script()
        self._step(script, state)
        for cli in nightly.CLIS:
            self.assertEqual(self._case_calls(script, cli), self.CASES)
        self.assertNotIn('demo', state['evals']['queue'])

    def test_a_partial_without_cli_keys_resets_on_a_new_trigger(self):
        state = self._capped()
        del state['evals']['partial']['demo']['keys']
        script, _step = self._new_claude(state)
        self.assertEqual(self._case_calls(script, 'codex'), self.CASES)

    def test_a_partial_without_cli_keys_gets_them_on_an_unchanged_run(self):
        state = self._capped()
        del state['evals']['partial']['demo']['keys']
        self._step(Script(), state, blocker=lambda cli: 'cap' if cli == 'claude' else None)
        script, _step = self._new_claude(state)
        self.assertEqual(self._case_calls(script, 'codex'), 0)


class AdvanceTests(unittest.TestCase):
    """FRS-9 at M6: clean static checks alone do not advance `catalog-last-verified`."""

    def _results(self, evals_ok):
        skills = age.read_skills(ROOT)
        results = {}
        for skill in skills:
            folder = os.path.join(ROOT, skill['section'], skill['name'])
            digest = age.content_hash(folder)
            results[skill['name']] = {'actions_run': 'a-1', 'actions_ok': True, 'actions_hash': digest,
                                      'mac_run': 'm-1', 'mac_ok': True, 'mac_at': smod.iso(NOW),
                                      'mac_hash': digest, 'evals_ok': evals_ok}
        return skills, results

    def _advanced(self, evals_ok, evals_required=True):
        skills, results = self._results(evals_ok)
        if evals_ok is None:
            for entry in results.values():
                entry.pop('evals_ok')
        today = (NOW + datetime.timedelta(days=1)).date()
        actions = age.advance_actions(results, today, age.POLICY_EVERY_CLEAN_RUN, now=NOW, root=ROOT,
                                      skills=skills, evals_required=evals_required)
        return [a for a in actions if a.get('op') == 'open_pr']

    def test_failing_evals_do_not_advance(self):
        self.assertEqual(self._advanced(False), [])

    def test_missing_evals_do_not_advance_at_m6(self):
        self.assertEqual(self._advanced(None), [])

    def test_passing_evals_advance(self):
        prs = self._advanced(True)
        self.assertEqual(len(prs), 1)
        self.assertIn('skills/review-change/SKILL.md', prs[0]['files'])


class ConfigTests(unittest.TestCase):
    def test_milestone_is_m6(self):
        config = runmod.load_config()
        self.assertEqual(config['milestone'], 'M6')
        self.assertIn(config['milestone'], runmod.dwell.MILESTONES)

    def test_new_kinds_are_known(self):
        self.assertIn(nightly.KIND_REGRESSION, fmod.FINDING_KINDS)
        self.assertIn(nightly.KIND_CANARY, fmod.ALERT_KINDS)
        self.assertIn(schedule.ALERT_KIND, fmod.ALERT_KINDS)


if __name__ == '__main__':
    unittest.main()
