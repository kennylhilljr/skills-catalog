"""Tests of the Mac code watch (issue #281, FRS-16, FRS-17).

Each half records the commit of the code it runs in its heartbeat; the
Actions half raises the `mac-code-stale` dwell alert when the Mac heartbeat's
commit has not been identical to `main` for 72 hours. Everything outside the
repository is a fake.
"""

import datetime
import io
import os
import subprocess
import types
import unittest
from unittest import mock

from freshness import finding as fmod
from freshness import github as ghmod
from freshness import run as runmod
from freshness import state as smod
from tests.test_freshness_run import NOW, FakeCli, FakeGitHub, _beat, _execute, _item

SHA = '1' * 40
SUBJECT = 'mac-code-stale:mac'
FP = fmod.fingerprint('dwell', SUBJECT)


def _ago(**kw):
    return smod.iso(NOW - datetime.timedelta(**kw))


class CompareGitHub(FakeGitHub):
    """FakeGitHub that answers `/compare/` with a fixed answer or raises an exception."""

    def __init__(self, state=None, items=(), answer=(200, {'status': 'identical'})):
        super().__init__(state, items)
        self.answer = answer

    def __call__(self, method, path, body):
        if method == 'GET' and '/compare/' in path:
            self.requests.append((method, path, body))
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer
        return super().__call__(method, path, body)

    def compares(self):
        return [p for m, p, b in self.requests if '/compare/' in p]


def _state(sha=SHA, watch=None, alert_open=False):
    state = smod.empty_state()
    recent = _ago(hours=1)
    mac = _beat(recent)
    if sha is not None:
        mac['sha'] = sha
    state['heartbeats'] = {'actions': _beat(recent), 'mac': mac}
    if watch is not None:
        state['code_watch'] = watch
    if alert_open:
        state['alerts'] = {FP: {'kind': 'dwell', 'subject': SUBJECT, 'issue': 77, 'evidence_sha': 'x',
                                'last_comment_at': _ago(days=1), 'last_reminder_at': None,
                                'announced': True, 'clean_runs': [], 'closed_at': None}}
    return state


def _subjects(job):
    return [a['subject'] for a in job.alerts]


def _alert(job):
    found = [a for a in job.alerts if a['subject'] == SUBJECT]
    return found[0] if len(found) == 1 else None


class CodeShaTests(unittest.TestCase):
    def test_actions_reads_github_sha(self):
        def boom(*a, **k):
            raise AssertionError('no git call expected')
        self.assertEqual(runmod.code_sha('actions', {'GITHUB_SHA': 'A' * 40}, run=boom), 'a' * 40)

    def test_mac_runs_git_rev_parse(self):
        seen = []

        def fake(argv, **kw):
            seen.append(list(argv))
            return types.SimpleNamespace(returncode=0, stdout=b'ABCDEF0123' * 4 + b'\n')
        self.assertEqual(runmod.code_sha('mac', {}, run=fake), 'abcdef0123' * 4)
        self.assertEqual(seen[0][:2], ['git', '-C'])
        self.assertEqual(seen[0][-2:], ['rev-parse', 'HEAD'])

    def test_mac_ignores_github_sha_and_uses_the_module_checkout(self):
        seen = []

        def fake(argv, **kw):
            seen.append(list(argv))
            return types.SimpleNamespace(returncode=0, stdout=b'2' * 40)
        self.assertEqual(runmod.code_sha('mac', {'GITHUB_SHA': '3' * 40}, run=fake), '2' * 40)
        self.assertEqual(seen[0][2], runmod.ROOT)

    def test_failures_return_none(self):
        self.assertIsNone(runmod.code_sha('mac', {}, run=lambda a, **k: types.SimpleNamespace(
            returncode=128, stdout=b'')))

        def oserror(argv, **kw):
            raise OSError('no git')

        def timeout(argv, **kw):
            raise subprocess.TimeoutExpired(argv, 10)
        self.assertIsNone(runmod.code_sha('mac', {}, run=oserror))
        self.assertIsNone(runmod.code_sha('mac', {}, run=timeout))
        self.assertIsNone(runmod.code_sha('mac', {}, run=lambda a, **k: types.SimpleNamespace(
            returncode=0, stdout=b'not-a-sha')))
        self.assertIsNone(runmod.code_sha('actions', {'GITHUB_SHA': 'zz'}, run=oserror))

    def test_mac_heartbeat_records_the_sha(self):
        fake = FakeGitHub()
        _execute('mac', fake, cli_run=FakeCli(), code_sha='b' * 40)
        self.assertEqual(fake.written_state()['heartbeats']['mac']['sha'], 'b' * 40)

    def test_unknown_sha_is_null(self):
        fake = FakeGitHub()
        _execute('actions', fake)
        self.assertIsNone(fake.written_state()['heartbeats']['actions']['sha'])


class DefaultDepsTests(unittest.TestCase):
    """`default_deps` wires the real sha into Deps for both halves."""

    def _deps(self, half, environ):
        seen = []

        def fake_run(argv, **kw):
            seen.append(list(argv))
            return types.SimpleNamespace(returncode=0, stdout=b'4' * 40 + b'\n')
        patches = [mock.patch.object(runmod.subprocess, 'run', fake_run),
                   mock.patch.object(runmod, 'load_local_config', return_value={}),
                   mock.patch.object(runmod, 'read_excluded', return_value=set()),
                   mock.patch.object(runmod, 'read_private_names', return_value=()),
                   mock.patch.object(runmod, 'EvalDeps', lambda *a, **k: None),
                   mock.patch.object(runmod, 'make_classifier', lambda *a, **k: None),
                   mock.patch.object(runmod, 'make_notify_run', lambda *a, **k: None)]
        for p in patches:
            p.start()
        try:
            deps = runmod.default_deps(half, True, environ=environ, clock=lambda: NOW)
        finally:
            for p in reversed(patches):
                p.stop()
        return deps, seen

    def test_actions_uses_github_sha(self):
        deps, seen = self._deps('actions', {'GITHUB_SHA': '5' * 40})
        self.assertEqual(deps.code_sha, '5' * 40)
        self.assertEqual(seen, [])

    def test_mac_uses_the_module_checkout_even_with_github_sha(self):
        deps, seen = self._deps('mac', {'GITHUB_SHA': '5' * 40})
        self.assertEqual(deps.code_sha, '4' * 40)
        self.assertEqual(seen, [['git', '-C', runmod.ROOT, 'rev-parse', 'HEAD']])

    def test_mac_sha_reaches_the_heartbeat_when_root_differs(self):
        deps, _ = self._deps('mac', {})
        fake = FakeGitHub()
        deps.github = ghmod.GitHub(runmod.REPO, 'tok' + 'en', transport=fake, bot_login='b' + '[bot]')
        deps.cli_run = FakeCli()
        deps.out = io.StringIO()
        deps.sleep = None
        deps.fetch_link = lambda url: (200, None)
        deps.fetch_text = lambda url: (200, 'x')
        deps.fetch_npm = lambda pkg: {'latest': '1.0.0', 'time': {}}
        deps.notify_run = lambda argv, **k: types.SimpleNamespace(returncode=0)
        other_root = os.path.join(runmod.ROOT, 'tests')
        job = runmod.Run('mac', deps, root=other_root, dry_run=False)
        job.execute()
        self.assertEqual(fake.written_state()['heartbeats']['mac']['sha'], '4' * 40)


class MacCodeWatchTests(unittest.TestCase):
    def test_identical_clears_the_watch(self):
        fake = CompareGitHub(_state(watch={'sha': SHA, 'since': _ago(days=10)}))
        ok, job, _ = _execute('actions', fake)
        self.assertNotIn(SUBJECT, _subjects(job))
        self.assertNotIn('code_watch', fake.written_state())
        self.assertEqual(fake.compares(), ['/repos/%s/compare/%s...main' % (runmod.REPO, SHA)])

    def test_behind_main_past_the_limit_alerts(self):
        fake = CompareGitHub(_state(watch={'sha': SHA, 'since': _ago(days=4)}),
                             answer=(200, {'status': 'ahead', 'ahead_by': 32}))
        ok, job, _ = _execute('actions', fake)
        alert = _alert(job)
        self.assertIsNotNone(alert)
        self.assertEqual(alert['kind'], 'dwell')
        self.assertIn('32 commits behind main', alert['evidence'])
        self.assertIn('git pull --ff-only', alert['what_to_change'])
        self.assertIn('git fetch origin && git checkout main && git reset --hard origin/main', alert['what_to_change'])

    def test_behind_main_within_the_limit_waits(self):
        since = _ago(days=1)
        fake = CompareGitHub(_state(watch={'sha': SHA, 'since': since}),
                             answer=(200, {'status': 'ahead', 'ahead_by': 32}))
        ok, job, _ = _execute('actions', fake)
        self.assertNotIn(SUBJECT, _subjects(job))
        self.assertEqual(fake.written_state()['code_watch'], {'sha': SHA, 'since': since})

    def test_first_stale_sighting_starts_the_watch(self):
        fake = CompareGitHub(_state(), answer=(200, {'status': 'ahead', 'ahead_by': 1}))
        ok, job, _ = _execute('actions', fake)
        self.assertNotIn(SUBJECT, _subjects(job))
        self.assertEqual(fake.written_state()['code_watch'], {'sha': SHA, 'since': smod.iso(NOW)})

    def test_another_stale_sha_keeps_the_dwell_start_and_the_alert(self):
        since = _ago(days=10)
        fake = CompareGitHub(_state(watch={'sha': '2' * 40, 'since': since}),
                             answer=(200, {'status': 'ahead', 'ahead_by': 5}))
        ok, job, _ = _execute('actions', fake)
        self.assertIsNotNone(_alert(job))
        self.assertEqual(fake.written_state()['code_watch'], {'sha': SHA, 'since': since})

    def test_missing_sha_alerts_without_a_compare(self):
        fake = CompareGitHub(_state(sha=None, watch={'sha': None, 'since': _ago(days=4)}))
        ok, job, _ = _execute('actions', fake)
        self.assertIn('no valid commit sha', _alert(job)['evidence'])
        self.assertEqual(fake.compares(), [])

    def test_unknown_commit_alerts(self):
        fake = CompareGitHub(_state(watch={'sha': SHA, 'since': _ago(days=4)}),
                             answer=(404, {'message': 'Not Found'}))
        ok, job, _ = _execute('actions', fake)
        self.assertIn('does not know commit', _alert(job)['evidence'])

    def test_compare_failure_without_a_watch_changes_nothing(self):
        out = io.StringIO()
        fake = CompareGitHub(_state(), answer=ghmod.NetworkError('x'))
        ok, job, _ = _execute('actions', fake, out=out)
        self.assertTrue(ok)
        self.assertNotIn(SUBJECT, _subjects(job))
        self.assertNotIn('code_watch', fake.written_state())
        self.assertIn('mac code check: skipped', out.getvalue())

    def test_compare_failure_with_a_stale_watch_keeps_alerting(self):
        watch = {'sha': SHA, 'since': _ago(days=4)}
        fake = CompareGitHub(_state(watch=watch), answer=ghmod.NetworkError('x'))
        ok, job, _ = _execute('actions', fake)
        self.assertTrue(ok)
        self.assertIn('compare request failed', _alert(job)['evidence'])
        self.assertEqual(fake.written_state()['code_watch'], watch)

    def test_mac_half_sends_no_compare(self):
        fake = CompareGitHub(_state(watch={'sha': SHA, 'since': _ago(days=4)}))
        _execute('mac', fake, cli_run=FakeCli())
        self.assertEqual(fake.compares(), [])

    def test_mac_commit_ahead_of_main_is_stale(self):
        fake = CompareGitHub(_state(watch={'sha': SHA, 'since': _ago(days=4)}),
                             answer=(200, {'status': 'behind', 'behind_by': 2, 'ahead_by': 0}))
        ok, job, _ = _execute('actions', fake)
        self.assertIn('not an ancestor of main', _alert(job)['evidence'])

    def test_diverged_is_stale(self):
        fake = CompareGitHub(_state(watch={'sha': SHA, 'since': _ago(days=4)}),
                             answer=(200, {'status': 'diverged', 'ahead_by': 3, 'behind_by': 1}))
        ok, job, _ = _execute('actions', fake)
        self.assertIn('diverged from main', _alert(job)['evidence'])

    def test_malformed_counts_still_alert(self):
        for answer in ({'status': 'ahead', 'ahead_by': 'bad'}, {'status': 'behind', 'behind_by': None},
                       {'status': 'diverged', 'ahead_by': [1], 'behind_by': -1}):
            fake = CompareGitHub(_state(watch={'sha': SHA, 'since': _ago(days=4)}), answer=(200, answer))
            ok, job, _ = _execute('actions', fake)
            self.assertTrue(ok, job.errors)
            self.assertIn('?', _alert(job)['evidence'])

    def test_non_dict_answer_is_stale(self):
        fake = CompareGitHub(_state(watch={'sha': SHA, 'since': _ago(days=4)}), answer=(200, ['x']))
        ok, job, _ = _execute('actions', fake)
        self.assertTrue(ok, job.errors)
        self.assertIn('unexpected compare status', _alert(job)['evidence'])

    def test_no_mac_heartbeat_drops_the_watch(self):
        state = _state(watch={'sha': SHA, 'since': _ago(days=4)})
        del state['heartbeats']['mac']
        fake = CompareGitHub(state)
        ok, job, _ = _execute('actions', fake)
        self.assertNotIn(SUBJECT, _subjects(job))
        self.assertNotIn('code_watch', fake.written_state())


class AlertLifecycleTests(unittest.TestCase):
    """Sequential Actions runs against an open `mac-code-stale` alert issue (FRS-27)."""

    def _runs(self, steps, state):
        """Run the Actions half once per (mac sha, compare answer); returns the closes and final state."""
        closes = []
        for i, (sha, answer) in enumerate(steps):
            state['heartbeats']['mac']['sha'] = sha
            fake = CompareGitHub(state, items=[_item(77, 'dwell', SUBJECT)], answer=answer)
            at = NOW + datetime.timedelta(days=i)
            state['heartbeats']['actions'] = _beat(smod.iso(at - datetime.timedelta(hours=1)))
            state['heartbeats']['mac'].update(last_success=smod.iso(at - datetime.timedelta(hours=1)))
            ok, job, _ = _execute('actions', fake, clock=lambda at=at: at, run_id='actions-%d' % i)
            self.assertTrue(ok, job.errors)
            closes += [(i, a) for a in job.actions if a['op'] == 'close' and a['fingerprint'] == FP]
            state = fake.written_state()
        return closes, state

    def test_stale_sha_changes_and_compare_failures_keep_the_alert_open(self):
        state = _state(watch={'sha': SHA, 'since': _ago(days=5)}, alert_open=True)
        stale = (200, {'status': 'ahead', 'ahead_by': 3})
        closes, state = self._runs([('2' * 40, stale), ('3' * 40, stale),
                                    ('3' * 40, ghmod.NetworkError('x')), ('3' * 40, ghmod.NetworkError('x'))],
                                   state)
        self.assertEqual(closes, [])
        entry = state['alerts'][FP]
        self.assertIsNone(entry['closed_at'])
        self.assertEqual(entry['clean_runs'], [])
        self.assertEqual(state['code_watch']['since'], _ago(days=5))

    def test_a_compare_failure_after_one_identical_run_does_not_close(self):
        state = _state(watch={'sha': SHA, 'since': _ago(days=5)}, alert_open=True)
        same = (200, {'status': 'identical'})
        closes, state = self._runs([(SHA, same), (SHA, ghmod.NetworkError('x')), (SHA, same)], state)
        self.assertEqual(closes, [])
        entry = state['alerts'][FP]
        self.assertIsNone(entry['closed_at'])
        self.assertEqual(entry['clean_runs'], ['actions-2'])
        self.assertNotIn('code_watch', state)

    def test_a_stale_run_after_one_identical_run_does_not_close(self):
        state = _state(watch={'sha': SHA, 'since': _ago(days=5)}, alert_open=True)
        same = (200, {'status': 'identical'})
        closes, state = self._runs([(SHA, same), ('2' * 40, (200, {'status': 'ahead', 'ahead_by': 1}))], state)
        self.assertEqual(closes, [])
        entry = state['alerts'][FP]
        self.assertIsNone(entry['closed_at'])
        self.assertEqual(entry['clean_runs'], [])
        self.assertEqual(state['code_watch']['sha'], '2' * 40)

    def test_a_missing_mac_heartbeat_after_one_identical_run_does_not_close(self):
        state = _state(watch={'sha': SHA, 'since': _ago(days=5)}, alert_open=True)
        closes, state = self._runs([(SHA, (200, {'status': 'identical'}))], state)
        del state['heartbeats']['mac']
        fake = CompareGitHub(state, items=[_item(77, 'dwell', SUBJECT)])
        at = NOW + datetime.timedelta(days=1)
        ok, job, _ = _execute('actions', fake, clock=lambda: at, run_id='actions-9')
        self.assertEqual([a for a in job.actions if a['op'] == 'close' and a['fingerprint'] == FP], [])
        self.assertIsNone(fake.written_state()['alerts'][FP]['closed_at'])

    def test_an_unexpected_error_holds_the_open_alert(self):
        state = _state(watch={'sha': SHA, 'since': _ago(days=5)}, alert_open=True)
        fake = CompareGitHub(state, items=[_item(77, 'dwell', SUBJECT)])
        with mock.patch.object(runmod.Run, '_check_mac_code', side_effect=RuntimeError('boom')):
            ok, job, _ = _execute('actions', fake)
        self.assertFalse(ok)
        self.assertIn('the check raised an error', _alert(job)['evidence'])

    def test_a_just_opened_alert_without_an_issue_number_is_held(self):
        state = _state(watch={'sha': SHA, 'since': _ago(days=5)}, alert_open=True)
        state['alerts'][FP]['issue'] = None
        del state['heartbeats']['mac']
        fake = CompareGitHub(state, items=[])
        ok, job, _ = _execute('actions', fake)
        self.assertIsNotNone(_alert(job))
        self.assertEqual(fake.written_state()['alerts'][FP]['clean_runs'], [])

    def test_two_identical_compares_close_the_alert(self):
        state = _state(watch={'sha': SHA, 'since': _ago(days=5)}, alert_open=True)
        same = (200, {'status': 'identical'})
        closes, state = self._runs([(SHA, same), (SHA, same)], state)
        self.assertEqual([i for i, _ in closes], [1])
        entry = state['alerts'][FP]
        self.assertEqual(entry['clean_runs'], ['actions-0', 'actions-1'])
        self.assertIsNotNone(entry['closed_at'])
        self.assertNotIn('code_watch', state)


if __name__ == '__main__':
    unittest.main()
