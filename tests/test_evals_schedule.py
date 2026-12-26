"""Tests for freshness/evals/schedule.py.

Requirements: EVL-12, EVL-13, EVL-14 (session counts), EVL-15 (docs/SPEC.md).
Contract: docs/DESIGN.md 7.7. A fake clock and temporary lock files; no
network, no CLI session, nothing outside a temporary folder.
"""

import copy
import datetime
import fcntl
import glob
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from freshness import alerts as A
from freshness import finding as F
from freshness import run as R
from freshness import state as S
from freshness.evals import schedule as E

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
HOUR = datetime.timedelta(hours=1)
DAY = datetime.timedelta(days=1)

VERSIONS = {'claude': '2.1.0', 'codex': '0.60.0'}
MODELS = {'claude': 'claude-opus-5-5', 'codex': 'gpt-5.5-codex'}
SKILLS = {'alpha': 'a' * 64, 'beta': 'b' * 64}


def IDLE():
    return ['launchd', 'python3 -m freshness.run --half mac']

HOLDER = (
    'import fcntl, sys, time\n'
    'f = open(sys.argv[1], "a+")\n'
    'fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)\n'
    'print("locked", flush=True)\n'
    'sys.stdin.read()\n'
)


def lockless_config(test):
    """Local config pointing at empty temporary iwb and prbot folders, removed after the test."""
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    return {'iwb_work_dir': os.path.join(tmp.name, 'iwb'), 'prbot_config_dir': os.path.join(tmp.name, 'prbot')}


def evaluated(skills=SKILLS, versions=VERSIONS, models=MODELS):
    """A state in which every skill was evaluated with these inputs."""
    state = S.empty_state()
    for name, digest in skills.items():
        E.record_eval(state, name, digest, versions, models, NOW - DAY)
    return state


class HeldLock:
    """Another process holding an exclusive flock on `path`, the way iwb and prbot hold theirs."""

    def __init__(self, path):
        self.path = path

    def __enter__(self):
        self.proc = subprocess.Popen([sys.executable, '-I', '-c', HOLDER, self.path],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        line = self.proc.stdout.readline()
        if line.strip() != 'locked':
            self.proc.kill()
            raise RuntimeError('lock holder did not start')
        return self

    def __exit__(self, *exc):
        self.proc.stdin.close()
        self.proc.wait(timeout=10)
        self.proc.stdout.close()


class TriggerTest(unittest.TestCase):
    """EVL-12: only a change makes a skill due."""

    def test_nothing_changed_nothing_due(self):
        state = evaluated()
        self.assertEqual(E.due(SKILLS, state, VERSIONS, MODELS, ()), {})
        # Days later, still nothing: no schedule makes an unchanged skill due.
        self.assertEqual(E.due(SKILLS, copy.deepcopy(state), VERSIONS, MODELS, []), {})

    def test_content_change_and_new_skill(self):
        state = evaluated()
        skills = dict(SKILLS, alpha='c' * 64, gamma='d' * 64)
        self.assertEqual(E.due(skills, state, VERSIONS, MODELS, ()),
                         {'alpha': ['content'], 'gamma': ['content']})

    def test_cli_version_change_makes_every_skill_due(self):
        state = evaluated()
        versions = dict(VERSIONS, codex='0.61.0')
        self.assertEqual(E.due(SKILLS, state, versions, MODELS, ()),
                         {'alpha': ['cli-version:codex'], 'beta': ['cli-version:codex']})

    def test_model_change(self):
        state = evaluated()
        models = dict(MODELS, claude='claude-sonnet-5-5')
        self.assertEqual(E.due(SKILLS, state, VERSIONS, models, ()),
                         {'alpha': ['model:claude'], 'beta': ['model:claude']})

    def test_upstream_hit_names_one_skill(self):
        state = evaluated()
        self.assertEqual(E.due(SKILLS, state, VERSIONS, MODELS, ['beta', 'not-a-skill']), {'beta': ['upstream']})

    def test_due_is_pure_and_record_eval_clears(self):
        state = evaluated()
        before = copy.deepcopy(state)
        skills = dict(SKILLS, alpha='e' * 64)
        E.due(skills, state, VERSIONS, MODELS, ['alpha'])
        self.assertEqual(state, before)
        E.enqueue(state, 'alpha', ['content'], NOW)
        E.record_eval(state, 'alpha', 'e' * 64, VERSIONS, MODELS, NOW)
        self.assertEqual(E.due(skills, state, VERSIONS, MODELS, ()), {})
        self.assertNotIn('alpha', state['evals']['queue'])


class CapTest(unittest.TestCase):
    """EVL-13: 3 runs per case per trigger, 40 sessions per CLI per day, the queue."""

    def test_case_runs_at_most_three_times_per_trigger(self):
        state = S.empty_state()
        first = E.trigger_key('a' * 64, VERSIONS, MODELS)
        for left in (2, 1, 0):
            self.assertEqual(E.record_case_run(state, 'alpha', 'positive-1', first), left)
        self.assertEqual(E.case_runs_left(state, 'alpha', 'positive-1', first), 0)
        with self.assertRaises(ValueError):
            E.record_case_run(state, 'alpha', 'positive-1', first)
        self.assertEqual(E.case_runs_left(state, 'alpha', 'negative-1', first), 3)
        second = E.trigger_key('a' * 64, dict(VERSIONS, claude='2.2.0'), MODELS)
        self.assertNotEqual(first, second)
        self.assertEqual(E.case_runs_left(state, 'alpha', 'positive-1', second), 3)

    def test_same_trigger_again_after_eval_gets_no_fresh_runs(self):
        state = S.empty_state()
        hit = E.trigger_key('a' * 64, VERSIONS, MODELS, upstream='finding-1')
        for _ in range(3):
            E.record_case_run(state, 'alpha', 'positive-1', hit)
        E.record_eval(state, 'alpha', 'a' * 64, VERSIONS, MODELS, NOW)
        self.assertEqual(E.case_runs_left(state, 'alpha', 'positive-1', hit), 0)
        other = E.trigger_key('a' * 64, VERSIONS, MODELS, upstream='finding-2')
        self.assertEqual(E.case_runs_left(state, 'alpha', 'positive-1', other), 3)

    def test_trigger_seen_again_after_another_gets_no_fresh_runs(self):
        state = S.empty_state()
        a = E.trigger_key('a' * 64, VERSIONS, MODELS)
        b = E.trigger_key('a' * 64, dict(VERSIONS, codex='0.61.0'), MODELS)
        for _ in range(3):
            E.record_case_run(state, 'alpha', 'positive-1', a)
        E.record_case_run(state, 'alpha', 'positive-1', b)
        self.assertEqual(E.case_runs_left(state, 'alpha', 'positive-1', a), 0)  # A, B, A
        self.assertEqual(E.case_runs_left(state, 'alpha', 'positive-1', b), 2)
        for n in range(E.TRIGGERS_KEPT):
            E.record_case_run(state, 'alpha', 'positive-1', 'k%d' % n)
        self.assertEqual(len(state['evals']['runs']['alpha']), E.TRIGGERS_KEPT)
        self.assertNotIn(a, state['evals']['runs']['alpha'])

    def test_config_default_and_file(self):
        self.assertEqual(E.session_cap({}), 40)
        with open(os.path.join(REPO, 'freshness', 'config.json'), encoding='utf-8') as handle:
            config = json.load(handle)
        self.assertEqual(E.session_cap(config), 120)
        R.load_config(os.path.join(REPO, 'freshness', 'config.json'))  # the runner still accepts the file
        for bad in (0, -1, True, '40'):
            with self.assertRaises(ValueError):
                E.session_cap({E.CONFIG_KEY: bad})

    def test_configured_cap_covers_a_full_re_evaluation_in_three_days(self):
        # Issue #325: every skill due at once must be able to finish before the 3-day queue alert.
        with open(os.path.join(REPO, 'freshness', 'config.json'), encoding='utf-8') as handle:
            cap = E.session_cap(json.load(handle))
        cases = 0
        for path in glob.glob(os.path.join(REPO, 'skills', '*', 'evals.json')):
            with open(path, encoding='utf-8') as handle:
                data = json.load(handle)
            cases += sum(len(data.get(section, [])) for section in ('positive', 'negative', 'execution'))
        self.assertGreater(cases, 0)
        # One session of each day's cap goes to the canary.
        self.assertGreaterEqual(E.QUEUE_ALERT_DAYS * (cap - 1), E.CASE_RUNS_PER_TRIGGER * cases)

    def test_41st_session_refused_while_other_cli_runs_then_queue_drains_first(self):
        config = {E.CONFIG_KEY: 40}
        cfg = lockless_config(self)
        state = S.empty_state()
        for _ in range(40):
            self.assertTrue(E.may_start(NOW, state, 'claude', config, cfg, processes=IDLE))
            E.record_session(state, 'claude', NOW)
        self.assertFalse(E.may_start(NOW, state, 'claude', config, cfg, processes=IDLE))
        self.assertTrue(E.blocker(NOW, state, 'claude', config, cfg, processes=IDLE).startswith('cap: claude'))
        self.assertTrue(E.may_start(NOW, state, 'codex', config, cfg, processes=IDLE))
        self.assertEqual(E.record_session(state, 'codex', NOW), 1)
        self.assertEqual(E.sessions_started(state, 'claude', NOW), 40)

        # The skills that did not fit wait for tomorrow.
        E.enqueue(state, 'zeta', ['content'], NOW)
        E.enqueue(state, 'beta', ['model:claude'], NOW)
        tomorrow = NOW + DAY
        self.assertTrue(E.may_start(tomorrow, state, 'claude', config, cfg, processes=IDLE))
        self.assertEqual(E.sessions_started(state, 'claude', tomorrow), 0)
        plan = E.order({'alpha': ['content'], 'beta': ['upstream']}, state)
        self.assertEqual(plan, [('beta', ['model:claude', 'upstream']), ('zeta', ['content']),
                                ('alpha', ['content'])])
        E.record_session(state, 'claude', tomorrow)
        self.assertEqual(state['evals']['sessions'], {'day': '2026-12-02', 'started': {'claude': 1}})
        self.assertNotIn('cost', json.dumps(state['evals']))  # counts only, never spend (EVL-14)

    def test_enqueue_keeps_first_day(self):
        state = S.empty_state()
        E.enqueue(state, 'alpha', ['content'], NOW)
        E.enqueue(state, 'alpha', ['upstream'], NOW + 2 * DAY)
        self.assertEqual(state['evals']['queue']['alpha'], {'since': '2026-12-01', 'reasons': ['content', 'upstream']})
        self.assertEqual(E.days_queued(state, 'alpha', NOW + 2 * DAY), 2)
        state['evals']['queue']['alpha']['since'] = 'not-a-day'
        first = E.queue_alerts(state, NOW)
        self.assertEqual([a['subject'] for a in first], [E.ALERT_SUBJECT])
        self.assertEqual(E.queue_alerts(state, NOW + DAY), first)  # same alert, deduplicated
        E.enqueue(state, 'beta', ['content'], NOW)
        state['evals']['queue']['beta']['since'] = 5
        self.assertEqual(len(E.queue_alerts(state, NOW)), 1)  # damaged days never raise
        self.assertEqual(sorted(n for n, _ in E.order({}, state)), ['alpha', 'beta'])  # no TypeError

    def test_queued_three_days_raises_one_deduplicated_alert(self):
        state = S.empty_state()
        E.enqueue(state, 'alpha', ['content'], NOW)
        E.enqueue(state, 'beta', ['content'], NOW + DAY)
        self.assertEqual(E.queue_alerts(state, NOW + 2 * DAY), [])
        raised = E.queue_alerts(state, NOW + 3 * DAY)
        self.assertEqual([(a['kind'], a['subject']) for a in raised], [('eval-queue', E.ALERT_SUBJECT)])

        actions, state = A.plan_alerts(raised, [], [], state, 'run-1', NOW + 3 * DAY)
        opened = [a for a in actions if a['op'] == 'open_issue']
        self.assertEqual(len(opened), 1)
        fp = F.fingerprint('eval-queue', E.ALERT_SUBJECT)
        self.assertEqual(opened[0]['fingerprint'], fp)
        self.assertIn('eval-queue', opened[0]['labels'])
        self.assertTrue(opened[0]['title'].startswith('freshness-alert: eval-queue: ' + E.ALERT_SUBJECT))

        # Next day the same skill is still queued: same fingerprint, same evidence, no new issue or comment.
        later = NOW + 4 * DAY
        again = E.queue_alerts(state, later)
        self.assertEqual(again[0]['evidence'], raised[0]['evidence'])
        open_issues = [{'number': 7, 'fingerprint': fp, 'closed_at': None}]
        actions, state = A.plan_alerts(again, open_issues, [], state, 'run-2', later)
        self.assertEqual([a for a in actions if a['op'] in ('open_issue', 'comment') and a.get('fingerprint') == fp],
                         [])

    def test_the_alert_lists_the_latest_blockers_of_each_skill(self):
        state = S.empty_state()
        E.enqueue(state, 'alpha', ['content'], NOW, blocked={'claude': 'cap: claude reached 120 sessions today'})
        E.enqueue(state, 'alpha', ['content'], NOW + DAY,
                  blocked={'codex': 'canary did not fire', 'claude': 'usage limit'})
        E.enqueue(state, 'beta', ['content'], NOW)
        entry = state['evals']['queue']['alpha']
        self.assertEqual(entry['since'], '2026-12-01')
        self.assertEqual(entry['blocked'], {'claude': 'usage limit', 'codex': 'canary did not fire'})
        E.enqueue(state, 'alpha', ['upstream'], NOW + 2 * DAY, blocked={'codex': 'session failed'})
        self.assertEqual(entry['blocked'], {'codex': 'session failed'})  # replaced, not merged
        alert = E.queue_alerts(state, NOW + 3 * DAY)[0]
        self.assertIn('- `alpha`: content, upstream; blocked: codex: session failed', alert['what_happened'])
        self.assertIn('- `beta`: content; blocked: not recorded', alert['what_happened'])
        self.assertNotIn('behind the daily session cap', alert['what_happened'])
        self.assertEqual(alert['evidence'], 'Oldest waiting skill queued since 2026-12-01.')
        entry['blocked'] = 'damaged'
        self.assertIn('blocked: not recorded', E.queue_alerts(state, NOW + 3 * DAY)[0]['what_happened'])

    def test_full_queue_raises_one_alert_not_a_storm(self):
        # Regression for the storm of 2026-12-23: a CLI update queued every skill and each raised its own alert.
        state = S.empty_state()
        names = ['skill-%02d' % i for i in range(12)]
        for name in names:
            E.enqueue(state, name, ['cli-version:claude'], NOW)
        raised = E.queue_alerts(state, NOW + 3 * DAY)
        self.assertEqual(len(raised), 1)
        for name in names:
            self.assertIn(name, raised[0]['what_happened'])
        actions, state = A.plan_alerts(raised, [], [], state, 'run-1', NOW + 3 * DAY)
        opened = [a for a in actions if a['op'] == 'open_issue']
        self.assertEqual(len(opened), 1)
        self.assertTrue(opened[0]['title'].startswith('freshness-alert: eval-queue: '))
        self.assertFalse([a for a in actions if (a.get('title') or '').startswith('freshness-alert: storm: ')])


class YieldTest(unittest.TestCase):
    """EVL-15: never start while iwb or prbot is working; checking never takes a lock."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = os.path.join(self.tmp.name, 'iwb')
        self.prbot = os.path.join(self.tmp.name, 'prbot')
        os.makedirs(self.work)
        os.makedirs(self.prbot)
        self.cfg = {'iwb_work_dir': self.work, 'prbot_config_dir': self.prbot}

    def tearDown(self):
        self.tmp.cleanup()

    def test_default_paths(self):
        paths = E.lock_paths({})
        home = os.path.expanduser('~')
        self.assertEqual(paths, [os.path.join(home, '.local', 'state', 'issue-worker-bots', 'work.lock'),
                                 os.path.join(home, '.local', 'state', 'issue-worker-bots', 'tick.lock'),
                                 os.path.join(home, '.config', 'prbot', 'watch.lock')])

    def test_held_locks_block_a_start(self):
        self.assertTrue(E.may_start(NOW, local_config=self.cfg, processes=IDLE))
        for folder, name in ((self.work, 'work.lock'), (self.work, 'tick.lock'), (self.prbot, 'watch.lock')):
            path = os.path.join(folder, name)
            with HeldLock(path):
                self.assertTrue(E.lock_held(path))
                self.assertFalse(E.may_start(NOW, local_config=self.cfg, processes=IDLE))
                self.assertEqual(E.blocker(NOW, local_config=self.cfg, processes=IDLE), 'held: ' + name)
            self.assertTrue(E.may_start(NOW, local_config=self.cfg, processes=IDLE), name)

    def test_stale_unlocked_file_does_not_block(self):
        for name in ('work.lock', 'tick.lock'):
            with open(os.path.join(self.work, name), 'w') as handle:
                handle.write('{"pid": 1}\n')
        open(os.path.join(self.prbot, 'watch.lock'), 'w').close()
        self.assertTrue(E.may_start(NOW, local_config=self.cfg, processes=IDLE))

    def test_checking_never_creates_or_locks(self):
        missing = os.path.join(self.work, 'work.lock')
        self.assertFalse(E.lock_held(missing))
        self.assertFalse(os.path.exists(missing))
        self.assertTrue(E.may_start(NOW, local_config=self.cfg, processes=IDLE))
        self.assertEqual(sorted(os.listdir(self.work) + os.listdir(self.prbot)), [])

        present = os.path.join(self.work, 'tick.lock')
        open(present, 'w').close()
        before = os.stat(present)
        opened = []
        real_open = os.open

        def spy_open(path, flags, *args):
            opened.append(flags)
            return real_open(path, flags, *args)

        def no_lock(*args, **kwargs):
            raise AssertionError('a check must not take a lock')

        with mock.patch.object(E.os, 'open', spy_open), mock.patch.object(fcntl, 'flock', no_lock), \
                mock.patch.object(fcntl, 'lockf', no_lock):
            self.assertFalse(E.lock_held(present))
        self.assertTrue(opened)
        for flags in opened:
            self.assertEqual(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC), 0)
        after = os.stat(present)
        self.assertEqual((before.st_size, before.st_mtime_ns), (after.st_size, after.st_mtime_ns))
        # Right after a check, a pass takes the lock at once.
        with open(present, 'a+') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_linux_proc_locks_parser(self):
        path = os.path.join(self.work, 'work.lock')
        open(path, 'w').close()
        st = os.stat(path)
        dev = '%02x:%02x:%d' % (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino)
        proc = os.path.join(self.tmp.name, 'locks')
        with open(proc, 'w') as handle:
            handle.write('1: POSIX  ADVISORY  WRITE 99 00:00:1 0 EOF\n')
        self.assertFalse(E._held_linux(st, proc))
        with open(proc, 'a') as handle:
            handle.write('2: FLOCK  ADVISORY  WRITE 1234 %s 0 EOF\n' % dev)
        self.assertTrue(E._held_linux(st, proc))
        self.assertTrue(E._held_linux(st, os.path.join(self.tmp.name, 'no-such-file')))

    def test_direct_prbot_review_blocks_a_start(self):
        for line in ('python3 pr-review-bots/prbot review 12 -R owner/repo',
                     'python3 -u prbot.py review 4', 'env PRBOT_REVIEW_TIMEOUT=60 prbot review 5',
                     'caffeinate -i prbot watch', 'nice -n 10 prbot review 5',
                     'caffeinate -t 3600 prbot watch', 'python3 -W ignore prbot review 6',
                     'sh -c "prbot review 7"',
                     'pr-review-bots/prbot review https://github.com/owner/repo/pull/3',
                     'prbot watch --from-queue queue'):
            self.assertFalse(E.may_start(NOW, local_config=self.cfg, processes=lambda: IDLE() + [line]), line)
            self.assertEqual(E.blocker(NOW, local_config=self.cfg, processes=lambda: [line]), 'running: prbot review')
        for line in ('vim prbot', 'prbot register claude', 'grep review prbot', 'rg prbot review',
                     'less prbot-review.log'):
            self.assertTrue(E.may_start(NOW, local_config=self.cfg, processes=lambda: [line]), line)
        self.assertFalse(E.may_start(NOW, local_config=self.cfg, processes=lambda: None))

    def test_list_processes_reads_ps(self):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout='a b\nprbot review 3\n', stderr='')

        self.assertEqual(E.list_processes(run), ['a b', 'prbot review 3'])
        self.assertEqual(calls, [['ps', '-axo', 'args=']])
        self.assertIsNone(E.list_processes(lambda argv, **kw: subprocess.CompletedProcess(argv, 1, '', '')))

        def missing(argv, **kwargs):
            raise FileNotFoundError(argv[0])

        self.assertIsNone(E.list_processes(missing))

    def test_unknown_platform_yields(self):
        path = os.path.join(self.work, 'work.lock')
        open(path, 'w').close()
        self.assertTrue(E.lock_held(path, platform='sunos5'))


class BackoffTest(unittest.TestCase):
    """EVL-15: 1, 2, 4, 8, 8 hours per CLI; a clean session resets it."""

    def setUp(self):
        self.cfg = lockless_config(self)

    def test_doubling_to_eight_hours_then_reset(self):
        state = S.empty_state()
        now = NOW
        hours = []
        for _ in range(5):
            self.assertTrue(E.may_start(now, state, 'codex', {}, self.cfg, processes=IDLE))
            hours.append(E.record_session_result(state, 'codex', now, usage_limit=True))
            self.assertFalse(E.may_start(now, state, 'codex', {}, self.cfg, processes=IDLE))
            self.assertTrue(E.may_start(now, state, 'claude', {}, self.cfg, processes=IDLE))  # per CLI
            until = E.backoff_until(state, 'codex', now)
            self.assertEqual(until, now + hours[-1] * HOUR)
            self.assertFalse(E.may_start(until - datetime.timedelta(seconds=1), state, 'codex', {}, self.cfg, processes=IDLE))
            now = until
        self.assertEqual(hours, [1, 2, 4, 8, 8])
        self.assertTrue(E.may_start(now, state, 'codex', {}, self.cfg, processes=IDLE))
        self.assertEqual(E.record_session_result(state, 'codex', now, usage_limit=False), 0)
        self.assertNotIn('codex', state['evals']['backoff'])
        self.assertEqual(E.record_usage_limit(state, 'codex', now), 1)


class StateMergeTest(unittest.TestCase):
    """The section survives the state round trip and the runner's three-way merge."""

    def test_round_trip_and_concurrent_merge(self):
        base = evaluated()
        E.enqueue(base, 'beta', ['content'], NOW)
        base = S.load(S.dump(base))
        self.assertEqual(S.load(S.dump(base)), base)

        ours = copy.deepcopy(base)
        E.record_session(ours, 'claude', NOW)
        E.record_usage_limit(ours, 'codex', NOW)
        E.record_eval(ours, 'beta', 'b' * 64, VERSIONS, MODELS, NOW)

        theirs = copy.deepcopy(base)
        E.enqueue(theirs, 'gamma', ['upstream'], NOW)
        E.record_session(theirs, 'codex', NOW)
        theirs['heartbeats'] = {'actions': S.iso(NOW)}
        theirs['evals']['extra'] = {'kept': True}

        merged = S.load(S.dump(R.merge_state(base, ours, theirs)))
        evals = merged['evals']
        self.assertEqual(evals['sessions']['started'], {'claude': 1, 'codex': 1})
        self.assertEqual(evals['backoff']['codex']['hours'], 1)
        self.assertEqual(sorted(evals['queue']), ['gamma'])
        self.assertEqual(evals['skills']['beta']['at'], S.iso(NOW))
        self.assertEqual(evals['extra'], {'kept': True})
        self.assertEqual(merged['heartbeats'], {'actions': S.iso(NOW)})
        self.assertEqual(E.due(SKILLS, merged, VERSIONS, MODELS, ()), {})


if __name__ == '__main__':
    unittest.main()
