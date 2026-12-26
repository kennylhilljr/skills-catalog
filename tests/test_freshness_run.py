"""Tests of the freshness runner, part 9 (FRS-16, FRS-26).

Everything outside the repository is a fake: the GitHub transport, the link,
text and npm fetchers, the CLI runner, the classifier and the notifier. No
test touches the network, GitHub, `gh`, `openclaw`, `claude` or `codex`.
"""

import builtins
import contextlib
import copy
import datetime
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import tempfile
import types
import unittest
from unittest import mock

from freshness import age
from freshness import alerts as amod
from freshness import canary
from freshness import checks
from freshness import classify as cmod
from freshness import cli_checks
from freshness import dwell
from freshness import finding as fmod
from freshness import github as ghmod
from freshness import run as runmod
from freshness import state as smod

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = runmod.REPO
BOT = 'skills-freshness' + '[bot]'
NOW = datetime.datetime(2026, 11, 18, 11, 0, tzinfo=datetime.timezone.utc)


def _skill_folders(root=ROOT):
    out = []
    for section in ('skills', '.held'):
        for name in sorted(os.listdir(os.path.join(root, section))):
            if os.path.isfile(os.path.join(root, section, name, 'SKILL.md')):
                out.append(name)
    return out


class FakeGitHub:
    """A transport for `github.GitHub`: answers reads, records every request."""

    def __init__(self, state=None, items=()):
        self.requests = []
        self.state_text = smod.dump(state) if state is not None else None
        self.items = list(items)
        self.blobs = []
        self.number = 500
        self.state_sha = 'a' * 40
        self.concurrent = []  # states the other half writes, one per conflicting ref move

    def writes(self):
        return [(m, p, b) for m, p, b in self.requests if m != 'GET']

    def written_state(self):
        texts = [b['content'] for m, p, b in self.requests
                 if m == 'POST' and p.endswith('/git/blobs') and '"heartbeats"' in b['content']]
        return json.loads(texts[-1]) if texts else None

    def _last_blob(self):
        return self.blobs[-1] if self.blobs else self.state_text

    def _conflict(self):
        if not self.concurrent:
            return False
        self._other_half_writes()
        return True

    def _other_half_writes(self):
        self.state_text = smod.dump(self.concurrent.pop(0))
        self.state_sha = format(int(self.state_sha, 16) + 1, '040x')

    def __call__(self, method, path, body):
        self.requests.append((method, path, body))
        prefix = '/repos/' + REPO
        assert path.startswith(prefix), path
        rel = path[len(prefix):]
        if method == 'GET':
            if rel == '':
                return 200, {'default_branch': 'main'}
            if rel == '/git/ref/heads/freshness-state':
                if self.state_text is None:
                    return 404, {'message': 'Not Found'}
                return 200, {'object': {'sha': self.state_sha}}
            if rel == '/git/ref/heads/main':
                return 200, {'object': {'sha': 'c' * 40}}
            if rel.startswith('/git/commits/'):
                return 200, {'tree': {'sha': 'd' * 40}}
            if rel.startswith('/git/trees/'):
                return 200, {'tree': [{'path': ghmod.STATE_PATH, 'type': 'blob', 'sha': 'e' * 40}]}
            if rel.startswith('/git/blobs/'):
                return 200, {'content': self.state_text or '', 'encoding': 'utf-8'}
            if rel.startswith('/issues?'):
                if 'page=1' not in rel:
                    return 200, []
                want = 'open' if 'state=open' in rel else 'closed'
                return 200, [i for i in self.items if i['state'] == want]
            if rel.startswith('/pulls/'):
                return 200, {'head': {'ref': 'x'}}
            return 404, {'message': 'Not Found'}
        if rel == '/git/blobs':
            self.blobs.append(body['content'])
            return 201, {'sha': 'b' * 40}
        if rel in ('/git/trees', '/git/commits'):
            return 201, {'sha': 'f' * 40}
        if rel == '/git/refs':
            if self._conflict():
                return 422, {'message': 'Reference already exists'}
            self.state_text = self._last_blob()
            return 201, {}
        if rel.startswith('/git/refs/'):
            if rel == '/git/refs/heads/freshness-state':
                if self._conflict():
                    return 422, {'message': 'Update is not a fast forward'}
                self.state_text = self._last_blob()
            return 200, {}
        if rel in ('/issues', '/pulls'):
            self.number += 1
            return 201, {'number': self.number,
                         'html_url': 'https://github.com/%s/issues/%d' % (REPO, self.number)}
        return 200, {}


def _item(number, kind, subject, state='open', is_pr=False, closed_at=None):
    item = {'number': number, 'state': state, 'closed_at': closed_at, 'user': {'login': BOT},
            'body': 'x\n\n' + fmod.marker(fmod.fingerprint(kind, subject)) + '\n'}
    if is_pr:
        item['pull_request'] = {}
    return item


class FakeCli:
    """The CLI runner of the Mac half: every command exists, at version 1.0.0."""

    def __init__(self):
        self.calls = []

    def __call__(self, argv, timeout=10):
        self.calls.append(list(argv))
        if argv[-1] == '--version':
            return 0, '1.0.0'
        return 0, 'Usage: tool [options]\n'


def _no_cli(argv, timeout=10):
    raise AssertionError('the Actions half must never run a CLI: %r' % (argv,))


def _no_call(prompt):
    raise AssertionError('no classifier call expected')


def _fetch_text(url):
    return 200, '# Page\n\nunchanged text\n'


def _dead(url):
    return 404, None


def _alive(url):
    return 200, None


def _beat(last_success, result='ok'):
    return {'run_id': 'r0', 'start': last_success, 'end': last_success, 'result': result,
            'counts': {}, 'last_success': last_success}


def _deps(fake, half, out=None, **kw):
    params = dict(
        github=ghmod.GitHub(REPO, 'tok' + 'en-value', transport=fake, bot_login=BOT),
        clock=lambda: NOW, fetch_link=_dead, fetch_text=_fetch_text,
        fetch_npm=lambda pkg: {'latest': '1.0.0', 'time': {}},
        cli_run=_no_cli, classifier=_no_call,
        notify_run=lambda argv, **k: types.SimpleNamespace(returncode=0),
        attention_fn=lambda *a: None,
        local_config={'slack_channel_id': 'C' + '0123', 'prbot_path': 'prbot', 'held_sources': {}},
        excluded=(), out=out if out is not None else io.StringIO(),
        run_id='%s-1' % half)
    params.update(kw)
    return runmod.Deps(**params)


def _execute(half, fake, root=ROOT, dry_run=False, **kw):
    deps = _deps(fake, half, **kw)
    job = runmod.Run(half, deps, root=root, dry_run=dry_run)
    ok = job.execute()
    return ok, job, deps


def _opened_titles(fake):
    return [b['title'] for m, p, b in fake.requests if m == 'POST' and p.endswith('/issues')]


class ActionsHalfTests(unittest.TestCase):
    def test_runs_every_cli_free_check_over_every_skill_folder(self):
        """FRS-26: every check of parts 2 and 6, over skills/ and .held/, zz-canary included."""
        seen = {name: [] for name in ('check_frontmatter', 'check_models', 'check_paths')}
        patches = []
        for name in seen:
            real = getattr(checks, name)

            def wrapper(folder, skill, *args, _real=real, _name=name, **kwargs):
                seen[_name].append(skill)
                return _real(folder, skill, *args, **kwargs)
            patches.append(mock.patch.object(checks, name, wrapper))
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            spies = {name: stack.enter_context(mock.patch.object(mod, name, wraps=getattr(mod, name)))
                     for mod, name in ((checks, 'check_description'), (runmod.links, 'check_links'),
                                       (age, 'age_findings'), (age, 'stale_actions'), (age, 'advance_actions'),
                                       (dwell, 'check_dwell'), (runmod.upstream, 'watch'),
                                       (canary, 'verify'))}
            ok, job, _ = _execute('actions', FakeGitHub())
        self.assertTrue(ok, job.errors)
        folders = _skill_folders()
        self.assertIn('zz-canary', folders)
        for name, skills in seen.items():
            self.assertEqual(sorted(skills), sorted(folders), name)
        for name, spy in spies.items():
            self.assertTrue(spy.called, name)
        described = [n for n, _d, _f in spies['check_description'].call_args[0][0]]
        self.assertEqual(sorted(described), sorted(folders))
        linked = {item[0] for item in spies['check_links'].call_args[0][0]}
        self.assertIn('zz-canary', linked)
        states = {c[0][0] for c in spies['check_dwell'].call_args_list}
        self.assertTrue({'mac-job', 'freshness-pr-unreviewed', 're-review'} <= states)
        for name in runmod.ACTIONS_CHECKS:
            self.assertIn(name, job.calls)

    def test_canary_rereview_never_raises_a_dwell_alert(self):
        """FRS-17, FRS-18: zz-canary stays past its max age, so its standing re-review is no fault."""
        job = runmod.Run('actions', _deps(FakeGitHub(smod.empty_state()), 'actions'))
        job.now = NOW
        job.load_state()
        old = smod.iso(NOW - datetime.timedelta(days=30))
        job.age_skills = [{'name': canary.CANARY}, {'name': 'some-skill'}]
        job.items = [{'number': n, 'state': 'open', 'is_pr': False, 'created_at': old,
                      'fingerprint': age.rereview_fingerprint(name)}
                     for n, name in ((1, canary.CANARY), (2, 'some-skill'))]
        job.config = dict(job.config, milestone='M2')
        job.actions_dwell()
        subjects = [a['subject'] for a in job.alerts if a['kind'] == 'dwell']
        self.assertEqual(subjects, ['re-review:some-skill'])
        self.assertEqual([r['skill'] for r in job.rereview], ['some-skill', canary.CANARY])

    def test_never_calls_a_cli_runner(self):
        with mock.patch.object(cli_checks, 'make_run', side_effect=AssertionError('no CLI')), \
                mock.patch.object(runmod.subprocess, 'run', side_effect=AssertionError('no subprocess')):
            ok, job, _ = _execute('actions', FakeGitHub(), cli_run=_no_cli, classifier=_no_call)
        self.assertTrue(ok, job.errors)
        for name in ('check_commands', 'check_cli_refs', 'check_cli_lag', 'check_held', 'announce'):
            self.assertNotIn(name, job.calls)

    def test_writes_a_heartbeat_to_the_state_branch_only(self):
        """FRS-16: start, end, result and counts, committed to freshness-state, no PR."""
        fake = FakeGitHub()
        ok, job, _ = _execute('actions', fake)
        self.assertTrue(ok, job.errors)
        written = fake.written_state()
        beat = written['heartbeats']['actions']
        self.assertEqual(beat['result'], 'ok')
        self.assertEqual(beat['run_id'], 'actions-1')
        self.assertEqual(beat['start'], smod.iso(NOW))
        self.assertEqual(beat['end'], smod.iso(NOW))
        self.assertEqual(beat['last_success'], smod.iso(NOW))
        self.assertEqual(beat['counts'].get('past-max-age'), 1)
        self.assertEqual(beat['counts'].get('deprecated-model'), 1)
        refs = [b['ref'] for m, p, b in fake.requests if m == 'POST' and p.endswith('/git/refs')]
        self.assertEqual(refs, [ghmod.STATE_REF])
        self.assertNotIn('freshness-state', json.dumps([b for m, p, b in fake.requests
                                                        if m == 'POST' and p.endswith('/pulls')]))

    def test_state_commit_credits_the_owner_once(self):
        """FRS-24: the commit made through cas_write_state carries the trailer once."""
        trailer = 'Co-authored-by: Kenny <29928292+kennylhilljr@users.noreply.github.com>'
        for state in (None, smod.empty_state()):
            fake = FakeGitHub(state)
            gh = ghmod.GitHub(REPO, 'test-' + 'token', transport=fake)
            parent = None if state is None else fake.state_sha
            self.assertTrue(runmod.cas_write_state(gh, '{}\n', parent, 'state (FRS-24)'))
            messages = [b['message'] for m, p, b in fake.requests
                        if m == 'POST' and p.endswith('/git/commits')]
            self.assertEqual(messages, ['state (FRS-24)\n\n' + trailer])

    def test_no_write_targets_main(self):
        fake = FakeGitHub()
        _execute('actions', fake)
        _execute('mac', fake, cli_run=FakeCli())
        for method, path, body in fake.writes():
            self.assertNotIn('heads/main', path)
            self.assertNotIn('merge', path)
            if isinstance(body, dict):
                self.assertNotEqual(body.get('ref'), 'refs/heads/main')

    def test_canary_mismatch_records_a_failed_run_and_a_canary_alert(self):
        state = smod.empty_state()
        state['heartbeats'] = {'actions': _beat('2026-11-17T11:00:00+00:00')}
        fake = FakeGitHub(state)
        ok, job, _ = _execute('actions', fake, fetch_link=_alive)  # the canary link answers: no dead-link
        self.assertFalse(ok)
        beat = fake.written_state()['heartbeats']['actions']
        self.assertEqual(beat['result'], 'failed')
        self.assertEqual(beat['last_success'], '2026-11-17T11:00:00+00:00')
        self.assertEqual(beat['counts'].get('canary'), 1)
        self.assertIn('freshness-alert: canary: zz-canary', _opened_titles(fake))

    def test_first_night_canary_counts_its_recorded_link_failure(self):
        fake = FakeGitHub()
        ok, job, _ = _execute('actions', fake, fetch_link=_dead)
        self.assertTrue(ok, job.errors)
        entry = fake.written_state()['links'][canary.CANARY_URL]
        self.assertEqual(entry['first_fail_at'], smod.iso(NOW))

    def test_stale_mac_heartbeat_raises_heartbeat_mac(self):
        state = smod.empty_state()
        state['heartbeats'] = {'mac': _beat(smod.iso(NOW - datetime.timedelta(hours=27)))}
        fake = FakeGitHub(state)
        ok, job, _ = _execute('actions', fake)
        self.assertTrue(ok, job.errors)
        self.assertIn('freshness-alert: heartbeat-mac: mac-job:mac', _opened_titles(fake))

    def test_fresh_mac_heartbeat_raises_nothing(self):
        state = smod.empty_state()
        state['heartbeats'] = {'mac': _beat(smod.iso(NOW - datetime.timedelta(hours=25)))}
        fake = FakeGitHub(state)
        _execute('actions', fake)
        self.assertFalse([t for t in _opened_titles(fake) if 'heartbeat' in t])

    def test_mac_never_seen_starts_the_watch_clock(self):
        fake = FakeGitHub()
        _execute('actions', fake)
        self.assertEqual(fake.written_state()['heartbeat_watch'], {'mac': smod.iso(NOW)})
        self.assertFalse([t for t in _opened_titles(fake) if 'heartbeat' in t])

    def test_dry_run_sends_no_write_request(self):
        fake = FakeGitHub()
        out = io.StringIO()
        deps = _deps(fake, 'actions', out=out)
        with mock.patch.object(runmod, 'default_deps', side_effect=AssertionError('deps are injected')):
            code = runmod.main(['--half', 'actions', '--dry-run'], deps=deps)
        self.assertEqual(code, 0)
        self.assertTrue(fake.requests)
        self.assertEqual(fake.writes(), [])
        self.assertIn('planned: ', out.getvalue())
        self.assertIn('heartbeat not written', out.getvalue())

    def test_dry_run_transport_refuses_writes(self):
        sent = []
        guarded = runmod.read_only(lambda m, p, b: sent.append(m) or (200, {}))
        guarded('GET', '/repos/' + REPO, None)
        with self.assertRaises(ghmod.RefusedWrite):
            guarded('POST', '/repos/' + REPO + '/issues', {})
        self.assertEqual(sent, ['GET'])

    def test_excluded_skill_is_never_read_or_named(self):
        hidden = 'zz-hidden-' + 'skill'
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        root = os.path.join(tmp, 'catalog')
        shutil.copytree(ROOT, root, ignore=shutil.ignore_patterns('.git', '__pycache__', 'server', 'logos',
                                                                  'assets', 'inventory'))
        folder = os.path.join(root, 'skills', hidden)
        os.makedirs(folder)
        with open(os.path.join(folder, 'SKILL.md'), 'w', encoding='utf-8') as handle:
            handle.write('---\nname: %s\ndescription: bad\n---\n\nclaude-3-opus-20240229 https://example.invalid/x\n'
                         % hidden)
        opened = []
        real_open = builtins.open

        def spy(file, *args, **kwargs):
            opened.append(str(file))
            return real_open(file, *args, **kwargs)
        fake = FakeGitHub()
        out = io.StringIO()
        with mock.patch.object(builtins, 'open', spy):
            _execute('actions', fake, root=root, excluded={hidden}, out=out)
        self.assertFalse([p for p in opened if hidden in p])
        everything = json.dumps(fake.requests) + out.getvalue()
        self.assertNotIn(hidden, everything)
        self.assertNotIn(fmod.fingerprint('past-max-age', hidden), everything)

    def test_unplaced_upstream_change_waits_for_the_mac_classifier(self):
        finding = {'kind': 'upstream-change', 'skill': 'claude-code-releases-github', 'subject': 'x',
                   'file': None, 'line': None, 'evidence': '+ nothing that names a skill', 'fix': None}
        fake = FakeGitHub()
        with mock.patch.object(runmod.upstream, 'watch', return_value=([finding], [], {})):
            ok, job, _ = _execute('actions', fake, classifier=_no_call)
        pending = fake.written_state()['upstream_pending']
        self.assertEqual(list(pending), [fmod.finding_fingerprint(finding)])
        self.assertFalse([t for t in _opened_titles(fake) if t.startswith('upstream-change')])

        replies = []

        def classifier(prompt):
            replies.append(prompt)
            return '{"affects": [], "reason": "no skill uses it"}'
        fake2 = FakeGitHub(fake.written_state())
        ok, job, _ = _execute('mac', fake2, cli_run=FakeCli(), classifier=classifier)
        self.assertEqual(len(replies), 1)
        self.assertEqual(fake2.written_state()['upstream_pending'], {})
        self.assertIn('upstream-change: claude-code-releases-github', _opened_titles(fake2))

    def test_upstream_changes_past_the_daily_cap_stay_pending(self):
        """Issue #307: the cap folds the 4th upstream issue into the storm; its finding is classified again later."""
        findings = [{'kind': 'upstream-change', 'skill': 'claude-code-releases-github', 'subject': 's%d' % n,
                     'file': None, 'line': None, 'evidence': '+ change %d' % n, 'fix': None} for n in range(4)]
        state = smod.empty_state()
        state['upstream_pending'] = {fmod.finding_fingerprint(f): f for f in findings}
        fake = FakeGitHub(state)
        deps = _deps(fake, 'mac', cli_run=FakeCli(),
                     classifier=lambda prompt: '{"affects": [], "reason": "no skill uses it"}')
        config = dict(runmod.load_config(), pipeline_proven=False)
        job = runmod.Run('mac', deps, config=config)
        job.execute()
        titles = _opened_titles(fake)
        self.assertEqual(len([t for t in titles if t.startswith('freshness-alert: storm')]), 1)
        bodies = [b['body'] for m, p, b in fake.requests if m == 'POST' and p.endswith('/issues')]
        fps = [fmod.finding_fingerprint(f) for f in findings]
        opened = {fp for fp in fps if any(fmod.marker(fp) in body for body in bodies)}
        pending = fake.written_state()['upstream_pending']
        self.assertTrue(pending, 'a folded finding waits for a run with room under the cap')
        self.assertEqual(opened | set(pending), set(fps), 'no upstream finding is lost')
        self.assertFalse(opened & set(pending))


class RobustnessTests(unittest.TestCase):
    def test_results_are_recorded_before_the_advance_rule_reads_them(self):
        state = smod.empty_state()
        state['results'] = {'zz-canary': {'actions_run': 'old', 'actions_ok': True, 'mac_run': None,
                                          'mac_ok': None, 'mac_at': None}}
        with mock.patch.object(age, 'advance_actions', wraps=age.advance_actions) as spy:
            _execute('actions', FakeGitHub(state))
        results = spy.call_args[0][0]
        self.assertEqual(results['zz-canary']['actions_run'], 'actions-1')
        self.assertFalse(results['zz-canary']['actions_ok'])  # it has findings this run

    def test_a_refused_write_still_writes_a_failed_heartbeat(self):
        state = smod.empty_state()
        state['heartbeats'] = {'actions': _beat('2026-11-17T11:00:00+00:00')}
        fake = FakeGitHub(state)
        deps = _deps(fake, 'actions')
        job = runmod.Run('actions', deps)
        with mock.patch.object(deps.github, 'apply', side_effect=ghmod.RefusedWrite('refused: planner bug')):
            self.assertFalse(job.execute())
        beat = fake.written_state()['heartbeats']['actions']
        self.assertEqual(beat['result'], 'failed')
        self.assertEqual(beat['last_success'], '2026-11-17T11:00:00+00:00')
        self.assertTrue(any(e.startswith('apply: RefusedWrite') for e in job.errors))

    def test_a_late_failure_records_every_result_as_failing(self):
        """Results are recorded after routing, alert planning and apply, so a late failure is never `ok`."""
        fake = FakeGitHub(smod.empty_state())
        deps = _deps(fake, 'actions')
        job = runmod.Run('actions', deps)
        with mock.patch.object(deps.github, 'apply', side_effect=ghmod.GitHubError('boom')):
            self.assertFalse(job.execute())
        results = fake.written_state()['results']
        self.assertEqual(sorted(results), sorted(_skill_folders()))
        self.assertEqual({e['actions_ok'] for e in results.values()}, {False})

    def test_an_alert_planning_failure_applies_nothing(self):
        fake = FakeGitHub(smod.empty_state())
        deps = _deps(fake, 'actions')
        job = runmod.Run('actions', deps)
        with mock.patch.object(amod, 'plan_alerts', side_effect=RuntimeError('planner bug')), \
                mock.patch.object(deps.github, 'apply', wraps=deps.github.apply) as apply:
            self.assertFalse(job.execute())
        self.assertFalse(apply.called)
        self.assertEqual(_opened_titles(fake), [])
        self.assertEqual({e['actions_ok'] for e in fake.written_state()['results'].values()}, {False})
        self.assertEqual(fake.written_state()['heartbeats']['actions']['result'], 'failed')
        self.assertTrue(any(e.startswith('alerts: RuntimeError') for e in job.errors))

    def test_a_mac_alert_planning_failure_announces_nothing(self):
        fake = FakeGitHub(smod.empty_state())
        deps = _deps(fake, 'mac', cli_run=FakeCli())
        job = runmod.Run('mac', deps)
        with mock.patch.object(amod, 'plan_alerts', side_effect=RuntimeError('planner bug')):
            self.assertFalse(job.execute())
        self.assertNotIn('announce', job.calls)
        self.assertEqual({e['mac_ok'] for e in fake.written_state()['results'].values()}, {False})

    def _advance_run(self, apply_results):
        """Run the Actions half with one planned advance PR; `apply_results(actions)` fakes each apply call."""
        fake = FakeGitHub(smod.empty_state())
        deps = _deps(fake, 'actions', private_names=[PRIVATE])
        job = runmod.Run('actions', deps)
        advance = [{'op': 'open_pr', 'fingerprint': 'f' * 64, 'title': 'advance', 'branch': 'b', 'files': {}}]
        calls = []

        def apply(actions):
            calls.append(list(actions))
            return apply_results(actions)
        with mock.patch.object(age, 'advance_actions', return_value=advance), \
                mock.patch.object(deps.github, 'apply', side_effect=apply):
            ok = job.execute()
        return ok, job, calls, advance

    def test_an_advance_waits_for_every_other_action(self):
        ok, job, calls, advance = self._advance_run(lambda actions: [{'op': a['op'], 'ok': True} for a in actions])
        self.assertTrue(ok, job.errors)
        self.assertEqual(len(calls), 2)
        self.assertNotIn(advance[0], calls[0])
        self.assertEqual(calls[1], advance)

    def test_a_partial_apply_failure_advances_nothing(self):
        def apply(actions):
            return [{'op': 'open_issue', 'ok': False, 'error': 'boom'}]
        ok, job, calls, advance = self._advance_run(apply)
        self.assertFalse(ok)
        self.assertEqual(len(calls), 1)
        self.assertNotIn(advance[0], calls[0])

    def test_an_undelivered_upstream_change_is_not_consumed(self):
        finding = {'kind': 'upstream-change', 'skill': 'claude-code-releases-github', 'subject': 'x',
                   'file': None, 'line': None, 'evidence': '+ nothing that names a skill', 'fix': None}
        base = smod.empty_state()
        old = {'sha256': 'old', 'extract': 'a', 'fetched_at': 't0', 'failures': 0, 'last_error': None, 'errors': []}
        base['sources'] = {'src': old, 'failing': dict(old, failures=1)}
        new = {'src': dict(old, sha256='new', extract='b', fetched_at='t1'),
               'failing': dict(old, failures=2, last_error='HTTP 500'),
               'first': dict(old, sha256='first')}
        fake = FakeGitHub(base)
        deps = _deps(fake, 'actions')
        job = runmod.Run('actions', deps)
        with mock.patch.object(runmod.upstream, 'watch', return_value=([], [], new)), \
                mock.patch.object(deps.github, 'apply', side_effect=ghmod.GitHubError('boom')):
            self.assertFalse(job.execute())
        sources = fake.written_state()['sources']
        self.assertEqual(sources['src'], old)
        self.assertEqual(sources['failing']['failures'], 2)  # failure counters keep counting
        self.assertEqual(sources['first']['sha256'], 'first')

        parked = smod.empty_state()
        parked['upstream_pending'] = {fmod.finding_fingerprint(finding): finding}
        fake = FakeGitHub(parked)
        deps = _deps(fake, 'mac', cli_run=FakeCli(), classifier=lambda prompt: '{"affects": [], "reason": "r"}')
        job = runmod.Run('mac', deps)
        failed = [{'op': 'open_issue', 'ok': False, 'error': 'boom'}]
        with mock.patch.object(deps.github, 'apply', return_value=failed) as apply:
            self.assertFalse(job.execute())
        self.assertTrue(apply.called)
        self.assertIn('classify', job.calls)  # the entry was classified, then kept
        self.assertEqual(list(fake.written_state()['upstream_pending']), [fmod.finding_fingerprint(finding)])

    def test_a_delivered_upstream_change_moves_the_source_on(self):
        fake = FakeGitHub(smod.empty_state())
        with mock.patch.object(runmod.upstream, 'watch', return_value=([], [], {'src': {'sha': 'new'}})):
            ok, job, _ = _execute('actions', fake)
        self.assertTrue(ok, job.errors)
        self.assertEqual(fake.written_state()['sources'], {'src': {'sha': 'new'}})

    def test_private_names_come_from_the_private_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'private.txt')
            self.assertEqual(runmod.read_private_names(path), ())
            name = 'secret' + '-repo'
            with open(path, 'w', encoding='utf-8') as handle:
                handle.write('# private\n' + name + '\n')
            self.assertEqual(runmod.read_private_names(path), (name,))

    def test_listing_failure_plans_nothing_and_records_a_failed_run(self):
        fake = FakeGitHub()
        deps = _deps(fake, 'actions')
        job = runmod.Run('actions', deps)
        with mock.patch.object(deps.github, 'list_bot_items', side_effect=ghmod.GitHubError('boom')):
            self.assertFalse(job.execute())
        self.assertEqual(_opened_titles(fake), [])
        self.assertEqual(fake.written_state()['heartbeats']['actions']['result'], 'failed')

    def _other_half(self, base, at):
        fresh = json.loads(json.dumps(base))
        fresh.setdefault('heartbeats', {})['mac'] = _beat(at)
        fresh.setdefault('results', {}).setdefault('zz-canary', {}).update(mac_run='m-' + at, mac_at=at)
        fresh['cli'] = {'claude': {'installed': at}}
        return fresh

    def _check_merged(self, fake, at):
        written = json.loads(fake.state_text)
        self.assertEqual(written['heartbeats']['mac']['last_success'], at)
        self.assertEqual(written['heartbeats']['actions']['run_id'], 'actions-1')
        self.assertEqual(written['results']['zz-canary']['mac_run'], 'm-' + at)
        self.assertEqual(written['results']['zz-canary']['actions_run'], 'actions-1')
        self.assertEqual(written['cli'], {'claude': {'installed': at}})

    def test_a_write_by_the_other_half_during_the_run_is_merged(self):
        base = smod.empty_state()
        base['heartbeats'] = {'mac': _beat('2026-11-17T11:30:00+00:00')}
        fake = FakeGitHub(base)
        deps = _deps(fake, 'actions')
        job = runmod.Run('actions', deps)
        real = deps.github.read_state
        calls = []

        def read_state():
            calls.append(1)
            if len(calls) == 2:  # the Mac commits while this run works
                fake.concurrent.append(self._other_half(base, '2026-11-18T11:00:30+00:00'))
                fake._other_half_writes()
            return real()
        with mock.patch.object(deps.github, 'read_state', side_effect=read_state):
            self.assertTrue(job.execute(), job.errors)
        self._check_merged(fake, '2026-11-18T11:00:30+00:00')

    def test_a_write_by_the_other_half_during_the_commit_is_merged(self):
        """The ref move is a compare-and-swap: a lost race re-reads and merges, never overwrites."""
        base = smod.empty_state()
        base['heartbeats'] = {'mac': _beat('2026-11-17T11:30:00+00:00')}
        fake = FakeGitHub(base)
        fake.concurrent.append(self._other_half(base, '2026-11-18T11:00:40+00:00'))
        ok, job, _ = _execute('actions', fake)
        self.assertTrue(ok, job.errors)
        self._check_merged(fake, '2026-11-18T11:00:40+00:00')
        moves = [b for m, p, b in fake.requests if m == 'PATCH' and p.endswith('/git/refs/heads/freshness-state')]
        self.assertEqual([b['force'] for b in moves], [False, False])

    def test_the_first_write_races_too(self):
        fake = FakeGitHub()
        fake.concurrent.append(self._other_half(smod.empty_state(), '2026-11-18T11:00:50+00:00'))
        ok, job, _ = _execute('actions', fake)
        self.assertTrue(ok, job.errors)
        self._check_merged(fake, '2026-11-18T11:00:50+00:00')

    def test_state_write_gives_up_after_repeated_conflicts(self):
        fake = FakeGitHub(smod.empty_state())
        fake.concurrent.extend(self._other_half(smod.empty_state(), '2026-11-18T11:0%d:00+00:00' % i)
                               for i in range(runmod.STATE_WRITE_ATTEMPTS))
        ok, job, _ = _execute('actions', fake)
        self.assertFalse(ok)
        self.assertTrue(any(e.startswith('state write') for e in job.errors))

    def _flaky_ref_moves(self, fake, failures, lands=False, then=None):
        """Wrap `fake` so the first `failures` state ref moves raise a network error.

        With `lands` the move happens and only its answer is lost; `then` is a
        state the other half commits on top of it before the retry.
        """
        left = [failures]
        heads = {}  # landed commit sha -> the ref sha it became

        def transport(method, path, body):
            if method == 'PATCH' and path.endswith('/git/refs/heads/freshness-state') and left[0]:
                left[0] -= 1
                if lands:
                    fake(method, path, body)
                    fake.state_sha = format(int(fake.state_sha, 16) + 1, '040x')
                    heads[body['sha']] = fake.state_sha
                    if then is not None:
                        fake.concurrent.append(then)
                        fake._other_half_writes()
                raise ghmod.NetworkError('network error: TimeoutError')
            if method == 'GET' and '/compare/' in path:
                fake.requests.append((method, path, body))
                commit, head = path.rsplit('/', 1)[1].split('...')
                landed = commit in heads and head == fake.state_sha
                return 200, {'status': ('identical' if heads.get(commit) == head else 'ahead') if landed
                             else 'diverged'}
            return fake(method, path, body)
        return transport

    def _flaky_execute(self, fake, failures, lands=False, then=None):
        slept = []
        deps = _deps(fake, 'mac', cli_run=FakeCli(), sleep=slept.append)
        transport = self._flaky_ref_moves(fake, failures, lands, then)
        deps.github = ghmod.GitHub(REPO, 'tok' + 'en-value', transport=transport, bot_login=BOT)
        job = runmod.Run('mac', deps)
        return job.execute(), job, slept

    def test_a_network_error_on_the_state_write_is_retried(self):
        """One dropped request after a wake must not cost the day's heartbeat (FRS-16, #178)."""
        fake = FakeGitHub(smod.empty_state())
        ok, job, slept = self._flaky_execute(fake, 1)
        self.assertTrue(ok, job.errors)
        self.assertEqual(slept, [runmod.STATE_WRITE_NETWORK_BACKOFF[0]])
        self.assertEqual(json.loads(fake.state_text)['heartbeats']['mac']['run_id'], 'mac-1')

    def test_a_state_write_whose_answer_was_lost_is_merged_not_doubled(self):
        fake = FakeGitHub(smod.empty_state())
        ok, job, _ = self._flaky_execute(fake, 1, lands=True)
        self.assertTrue(ok, job.errors)
        beat = json.loads(fake.state_text)['heartbeats']['mac']
        self.assertEqual((beat['run_id'], beat['result']), ('mac-1', 'ok'))
        moves = [p for m, p, b in fake.requests if m == 'PATCH' and p.endswith('/git/refs/heads/freshness-state')]
        self.assertEqual(len(moves), 1)  # the landed write is recognised, not committed again

    def test_a_landed_state_write_under_a_later_write_of_the_other_half_is_not_redone(self):
        other = smod.empty_state()
        other['heartbeats'] = {'actions': _beat('2026-11-18T11:00:00+00:00')}
        fake = FakeGitHub(smod.empty_state())
        ok, job, _ = self._flaky_execute(fake, 1, lands=True, then=other)
        self.assertTrue(ok, job.errors)
        moves = [p for m, p, b in fake.requests if m == 'PATCH' and p.endswith('/git/refs/heads/freshness-state')]
        self.assertEqual(len(moves), 1)
        self.assertTrue(any('/compare/' in p for m, p, b in fake.requests))
        self.assertEqual(json.loads(fake.state_text), other)  # the newer write is not overwritten

    def test_a_last_state_write_that_landed_without_an_answer_counts(self):
        fake = FakeGitHub(smod.empty_state())
        failures = len(runmod.STATE_WRITE_NETWORK_BACKOFF) + 1
        slept = []
        deps = _deps(fake, 'mac', cli_run=FakeCli(), sleep=slept.append)
        flaky = self._flaky_ref_moves(fake, failures - 1)
        last = self._flaky_ref_moves(fake, 1, lands=True)
        moves = [0]

        def transport(method, path, body):
            if method == 'PATCH' and path.endswith('/git/refs/heads/freshness-state'):
                moves[0] += 1
                return (last if moves[0] == failures else flaky)(method, path, body)
            return last(method, path, body)
        deps.github = ghmod.GitHub(REPO, 'tok' + 'en-value', transport=transport, bot_login=BOT)
        job = runmod.Run('mac', deps)
        self.assertTrue(job.execute(), job.errors)
        self.assertEqual(slept, list(runmod.STATE_WRITE_NETWORK_BACKOFF))
        self.assertEqual(json.loads(fake.state_text)['heartbeats']['mac']['run_id'], 'mac-1')

    def test_state_write_gives_up_after_repeated_network_errors(self):
        fake = FakeGitHub(smod.empty_state())
        ok, job, slept = self._flaky_execute(fake, len(runmod.STATE_WRITE_NETWORK_BACKOFF) + 1)
        self.assertFalse(ok)
        self.assertEqual(slept, list(runmod.STATE_WRITE_NETWORK_BACKOFF))
        self.assertTrue(any(e.startswith('state write: network error') for e in job.errors), job.errors)

    def test_merge_state_rules(self):
        base = {'a': 1, 'b': {'x': 1, 'y': 1}, 'gone': 1, 'kept': {'k': 1}, 'parked': {'e': 1}}
        ours = {'a': 2, 'b': {'x': 2, 'y': 1}, 'kept': {'k': 1}}
        fresh = {'a': 3, 'b': {'x': 1, 'y': 3}, 'gone': 1, 'kept': {'k': 1}, 'new': 4, 'parked': {'e': 2}}
        self.assertEqual(runmod.merge_state(base, ours, fresh),
                         {'a': 2, 'b': {'x': 2, 'y': 3}, 'kept': {'k': 1}, 'new': 4, 'parked': {'e': 2}})

    def test_a_concurrent_announcement_of_a_new_alert_survives_the_merge(self):
        """Actions opens the alert, the Mac announces it from the old state, Actions loses its CAS."""
        entry = {'kind': 'k', 'announced': False, 'last_reminder_at': None}
        base = smod.empty_state()
        fake = FakeGitHub(base)
        deps = _deps(fake, 'actions')
        job = runmod.Run('actions', deps)
        job.now = smod.require_utc(deps.clock())
        job.load_state()
        job.state['alerts'] = {'fp': dict(entry)}
        mac = json.loads(json.dumps(base))
        mac['alerts'] = {'fp': dict(entry, announced=True, last_reminder_at='2026-11-18T11:00:00+00:00')}
        fake.concurrent.append(mac)  # the Mac's write lands before this run's ref move
        job.write_state()
        alert = json.loads(fake.state_text)['alerts']['fp']
        self.assertTrue(alert['announced'])
        self.assertEqual(alert['last_reminder_at'], '2026-11-18T11:00:00+00:00')

    def test_a_reparked_upstream_finding_survives_the_mac_clearing_it(self):
        base = {'upstream_pending': {'fp': {'evidence': 'old'}}}
        mac = {'upstream_pending': {}}
        actions = {'upstream_pending': {'fp': {'evidence': 'new'}}}
        self.assertEqual(runmod.merge_state(base, mac, actions), actions)

    def test_a_failed_check_advances_nothing(self):
        state = smod.empty_state()
        state['results'] = {'zz-canary': {'actions_run': 'old', 'actions_ok': True}}
        fake = FakeGitHub(state)
        with mock.patch.object(checks, 'check_models', side_effect=RuntimeError('broken')), \
                mock.patch.object(age, 'advance_actions', wraps=age.advance_actions) as advance:
            ok, job, _ = _execute('actions', fake)
        self.assertFalse(ok)
        self.assertFalse(advance.called)
        self.assertIs(fake.written_state()['results']['zz-canary']['actions_ok'], False)

    def test_notify_runner_uses_the_configured_path(self):
        run = runmod.make_notify_run('/opt/tools/bin' + os.pathsep + '/usr/bin')
        path = run.keywords['env']['PATH'].split(os.pathsep)
        self.assertEqual(path[1:], ['/opt/tools/bin', '/usr/bin'])
        self.assertTrue(path[0].endswith(os.path.join('.local', 'bin')))


class FailingCommentGitHub(FakeGitHub):
    """A FakeGitHub whose comments on the issue or PR numbers in `fail` are rejected."""

    def __init__(self, state=None, items=(), fail=()):
        super().__init__(state, items)
        self.fail = set(fail)

    def __call__(self, method, path, body):
        for number in self.fail:
            if method == 'POST' and path.endswith('/issues/%d/comments' % number):
                self.requests.append((method, path, body))
                return 422, {'message': 'Validation Failed'}
        return super().__call__(method, path, body)

    def comments(self):
        return [int(p.split('/')[-2]) for m, p, b in self.requests if m == 'POST' and p.endswith('/comments')]


def _evidence_finding(subject, evidence):
    return {'kind': 'model-retired', 'skill': 'zz-canary', 'subject': subject, 'file': 'skills/x/SKILL.md',
            'line': 1, 'evidence': evidence, 'fix': None}


class EvidenceCommentTests(unittest.TestCase):
    """FRS-13: a changed-evidence comment that fails is planned again (issue #97)."""

    OLD = 'old evidence'
    NEW = 'new evidence'

    def _state(self, *founds):
        state = smod.empty_state()
        state['findings'] = {fmod.finding_fingerprint(f): {'evidence_sha': fmod.evidence_sha(self.OLD)}
                             for f in founds}
        return state

    def _items(self, pairs):
        items = []
        for number, found, is_pr in pairs:
            item = {'number': number, 'state': 'open', 'closed_at': None, 'user': {'login': BOT},
                    'body': 'x\n\n' + fmod.marker(fmod.finding_fingerprint(found)) + '\n'}
            if is_pr:
                item['pull_request'] = {}
            items.append(item)
        return items

    def _run(self, fake, founds, as_='issue', dry_run=False, apply=None, plan_alerts=None):
        """One Actions run that finds `founds`, with real routing output, planning, apply and state write."""
        real_checks = runmod.Run.actions_checks
        real_route = runmod.rmod.route
        subjects = {f['subject'] for f in founds}

        def actions_checks(job):
            real_checks(job)
            job.findings += [dict(f) for f in founds]

        def route(found, *a, **k):
            if found['subject'] in subjects:
                return {'finding': found, 'as': as_, 'labels': ['freshness'], 'title': 'fix ' + found['subject'],
                        'body': 'b', 'files': {}}
            return real_route(found, *a, **k)
        deps = _deps(fake, 'actions', private_names=[PRIVATE])
        job = runmod.Run('actions', deps, dry_run=dry_run)
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(runmod.Run, 'actions_checks', actions_checks))
            stack.enter_context(mock.patch.object(runmod.rmod, 'route', side_effect=route))
            if apply is not None:
                stack.enter_context(mock.patch.object(deps.github, 'apply', side_effect=apply))
            if plan_alerts is not None:
                stack.enter_context(mock.patch.object(amod, 'plan_alerts', side_effect=plan_alerts))
            job.execute()
        return job

    def _sha(self, state, found):
        return state['findings'][fmod.finding_fingerprint(found)]['evidence_sha']

    def test_failed_finding_comment_retries_from_persisted_state(self):
        for is_pr in (False, True):
            with self.subTest(is_pr=is_pr):
                found = _evidence_finding('retry-%s' % is_pr, self.NEW)
                items = self._items([(41, found, is_pr)])
                as_ = 'pr' if is_pr else 'issue'
                fake = FailingCommentGitHub(self._state(found), items, fail=[41])
                self._run(fake, [found], as_)
                self.assertEqual(fake.comments(), [41])
                state = fake.written_state()
                self.assertEqual(self._sha(state, found), fmod.evidence_sha(self.OLD))

                fake = FailingCommentGitHub(state, items)
                job = self._run(fake, [found], as_)
                self.assertEqual(fake.comments(), [41], 'the failed comment is planned again')
                self.assertFalse([e for e in job.errors if e.startswith('apply')], job.errors)
                state = fake.written_state()
                self.assertEqual(self._sha(state, found), fmod.evidence_sha(self.NEW))

                fake = FailingCommentGitHub(state, items)
                self._run(fake, [found], as_)
                self.assertEqual(fake.comments(), [], 'delivered evidence is not commented again')

    def test_a_mixed_batch_advances_only_the_delivered_finding(self):
        ok_found = _evidence_finding('delivered', self.NEW)
        bad_found = _evidence_finding('rejected', self.NEW)
        items = self._items([(51, ok_found, False), (52, bad_found, True)])
        fake = FailingCommentGitHub(self._state(ok_found, bad_found), items, fail=[52])
        self._run(fake, [ok_found, bad_found])
        self.assertEqual(sorted(fake.comments()), [51, 52])
        state = fake.written_state()
        self.assertEqual(self._sha(state, ok_found), fmod.evidence_sha(self.NEW))
        self.assertEqual(self._sha(state, bad_found), fmod.evidence_sha(self.OLD))
        fake = FailingCommentGitHub(state, items)
        self._run(fake, [ok_found, bad_found])
        self.assertEqual(fake.comments(), [52])

    def test_undelivered_or_mismatched_results_keep_the_old_hash(self):
        found = _evidence_finding('kept', self.NEW)
        items = self._items([(61, found, False)])

        def raises(actions):
            raise ghmod.GitHubError('boom')

        def missing(actions):
            return []

        def wrong_fp(actions):
            return [{'op': a['op'], 'fingerprint': 'f' * 64, 'ok': True} for a in actions]

        def wrong_op(actions):
            return [{'op': 'open_issue', 'fingerprint': a['fingerprint'], 'ok': True} for a in actions]

        def truthy_not_true(actions):
            return [{'op': a['op'], 'fingerprint': a['fingerprint'], 'ok': 1} for a in actions]
        for apply in (raises, missing, wrong_fp, wrong_op, truthy_not_true):
            with self.subTest(apply=apply.__name__):
                fake = FailingCommentGitHub(self._state(found), items)
                self._run(fake, [found], apply=apply)
                self.assertEqual(self._sha(fake.written_state(), found), fmod.evidence_sha(self.OLD))

    def test_a_comment_without_the_evidence_field_records_nothing(self):
        found = _evidence_finding('plain', self.NEW)
        fp = fmod.finding_fingerprint(found)
        job = runmod.Run('actions', _deps(FakeGitHub(), 'actions'))
        job.state = self._state(found)
        job.now = datetime.datetime(2026, 11, 18, 12, 0, tzinfo=datetime.timezone.utc)
        action = {'op': 'comment', 'fingerprint': fp, 'number': 1, 'body': 'b'}
        job._acknowledge_evidence([action], [{'op': 'comment', 'fingerprint': fp, 'ok': True}])
        self.assertEqual(self._sha(job.state, found), fmod.evidence_sha(self.OLD))
        action['finding_evidence_sha'] = fmod.evidence_sha(self.NEW)
        job._acknowledge_evidence([action], [{'op': 'comment', 'fingerprint': fp, 'ok': True}])
        self.assertEqual(self._sha(job.state, found), fmod.evidence_sha(self.NEW))

    def test_an_alert_comment_moves_the_alert_hash_only_once_it_landed(self):
        # FRS-25: a failed storm or "Evidence changed" comment is planned again.
        fp = fmod.fingerprint('storm', '2026-11-18')
        job = runmod.Run('actions', _deps(FakeGitHub(), 'actions'))
        job.state = smod.empty_state()
        job.now = datetime.datetime(2026, 11, 18, 12, 0, tzinfo=datetime.timezone.utc)
        job.state['alerts'][fp] = {'kind': 'storm', 'evidence_sha': 'old', 'last_comment_at': None}
        action = {'op': 'comment', 'fingerprint': fp, 'number': 20, 'body': 'b', 'alert_evidence_sha': 'new'}
        job._acknowledge_evidence([action], [{'op': 'comment', 'fingerprint': fp, 'number': 20, 'ok': False}])
        self.assertEqual(job.state['alerts'][fp]['evidence_sha'], 'old')
        self.assertIsNone(job.state['alerts'][fp]['last_comment_at'])
        job._acknowledge_evidence([action], [{'op': 'comment', 'fingerprint': fp, 'number': 20, 'ok': True}])
        self.assertEqual(job.state['alerts'][fp]['evidence_sha'], 'new')
        self.assertEqual(job.state['alerts'][fp]['last_comment_at'], smod.iso(job.now))
        self.assertEqual(fmod.validate_action(action), [])

    def test_skipped_apply_and_dry_run_keep_the_old_hash(self):
        found = _evidence_finding('skipped', self.NEW)
        items = self._items([(71, found, False)])
        fake = FailingCommentGitHub(self._state(found), items)
        self._run(fake, [found], plan_alerts=RuntimeError('planner bug'))
        self.assertEqual(fake.comments(), [])
        self.assertEqual(self._sha(fake.written_state(), found), fmod.evidence_sha(self.OLD))

        fake = FailingCommentGitHub(self._state(found), items)
        job = self._run(fake, [found], dry_run=True)
        self.assertEqual(fake.comments(), [])
        self.assertEqual(self._sha(job.state, found), fmod.evidence_sha(self.OLD))

    def test_the_comment_action_keeps_its_hash_through_the_scrub_and_validation(self):
        found = _evidence_finding('shape', self.NEW)
        state = self._state(found)
        item = {'finding': found, 'as': 'issue', 'labels': [], 'title': 't', 'body': 'b', 'files': {}}
        open_items = [{'number': 81, 'fingerprint': fmod.finding_fingerprint(found)}]
        actions = amod.plan_findings([item], open_items, state)
        self.assertEqual(actions[0]['finding_evidence_sha'], fmod.evidence_sha(self.NEW))
        self.assertEqual(fmod.validate_action(actions[0]), [])

    def test_an_acknowledged_hash_survives_a_concurrent_state_write(self):
        found = _evidence_finding('merged', self.NEW)
        items = self._items([(91, found, False)])
        base = self._state(found)
        fake = FailingCommentGitHub(base, items)
        other = copy.deepcopy(base)
        other['heartbeats'] = {'mac': _beat('2026-11-18T10:00:00+00:00')}
        fake.concurrent = [other]
        self._run(fake, [found])
        self.assertEqual(fake.concurrent, [], 'the other half wrote in between')
        state = smod.load(fake.state_text)
        self.assertEqual(self._sha(state, found), fmod.evidence_sha(self.NEW))
        self.assertEqual(state['heartbeats']['mac']['run_id'], 'r0')


PRIVATE = 'zz-' + 'hidden-' + 'repo'
OTHER_PRIVATE = 'zz-' + 'second-' + 'repo'


def _finding(subject):
    return {'kind': 'model-retired', 'skill': 'zz-canary', 'subject': subject, 'file': 'skills/x/SKILL.md',
            'line': 1, 'evidence': 'synthetic evidence', 'fix': None}


def _pr_item(found, text):
    return {'finding': found, 'as': 'pr', 'labels': ['freshness'], 'title': 'fix ' + found['subject'],
            'body': 'Generated fix.', 'files': {'skills/x/SKILL.md': text}}


def _age_pr(text, fp='a' * 64):
    return {'op': 'open_pr', 'fingerprint': fp, 'title': 'freshness: advance', 'body': 'b\n' + fmod.marker(fp),
            'labels': ['freshness'], 'files': {'skills/x/SKILL.md': text}, 'branch': fmod.branch_name(fp)}


class PrivateListTests(unittest.TestCase):
    """FRS-29, FRS-30: a bot PR is published only with the private repo list (issue #99)."""

    def _route(self, half, deps_kw, texts):
        out = io.StringIO()
        fake = FakeGitHub(smod.empty_state())
        deps = _deps(fake, half, out=out, cli_run=FakeCli(), **deps_kw)
        job = runmod.Run(half, deps)
        job.now = NOW
        job.load_state()
        job.items = []
        job.findings = [_finding('s%d' % i) for i in range(len(texts))]
        by_subject = {f['subject']: t for f, t in zip(job.findings, texts)}

        def route(found, *a, **k):
            return _pr_item(found, by_subject[found['subject']])
        with mock.patch.object(runmod.rmod, 'route', side_effect=route):
            job.route_findings()
        return job, out.getvalue(), fake

    def _assert_no_names(self, *texts):
        for text in texts:
            self.assertNotIn(PRIVATE, text)
            self.assertNotIn(OTHER_PRIVATE, text)

    def test_list_text_is_parsed_like_the_scrub(self):
        text = '# private repos\n%s\n\n  %s  # trailing\r\n%s\n#only a comment\n' % (
            PRIVATE, OTHER_PRIVATE, PRIVATE)
        self.assertEqual(runmod.parse_private_names(text), (PRIVATE, OTHER_PRIVATE))

    def test_missing_empty_or_comment_only_secret_is_unavailable(self):
        for environ in ({}, {'FRESHNESS_PRIVATE_REPOS': ''}, {'FRESHNESS_PRIVATE_REPOS': ' \n'},
                        {'FRESHNESS_PRIVATE_REPOS': '# none yet\n  # still none\n'}):
            self.assertEqual(runmod.private_names_from_env(environ), ())
        self.assertEqual(runmod.private_names_from_env({'FRESHNESS_PRIVATE_REPOS': PRIVATE + '\n' + OTHER_PRIVATE}),
                         (PRIVATE, OTHER_PRIVATE))

    def test_omitted_or_empty_names_fail_closed(self):
        fake = FakeGitHub(smod.empty_state())
        self.assertFalse(_deps(fake, 'actions').private_list_ok)
        self.assertFalse(_deps(fake, 'actions', private_names=()).private_list_ok)
        self.assertFalse(_deps(fake, 'actions', private_names=['', '  ']).private_list_ok)
        self.assertTrue(_deps(fake, 'actions', private_names=[PRIVATE]).private_list_ok)

    def _default_deps(self, half, environ):
        with mock.patch.object(runmod, 'read_excluded', return_value=set()), \
                mock.patch.object(runmod, 'load_local_config', return_value={}):
            return runmod.default_deps(half, dry_run=True, environ=environ, clock=lambda: NOW)

    def test_actions_half_reads_only_the_injected_environment(self):
        environ = {'FRESHNESS_PRIVATE_REPOS': '# list\n' + PRIVATE + '\n' + OTHER_PRIVATE + '\n'}
        with mock.patch.object(runmod, 'read_private_names', side_effect=AssertionError('no Mac file')), \
                mock.patch.dict(os.environ, {'FRESHNESS_PRIVATE_REPOS': 'zz-not-this-one'}):
            deps = self._default_deps('actions', environ)
            self.assertEqual(deps.private_names, (PRIVATE, OTHER_PRIVATE))
            self.assertTrue(deps.private_list_ok)
            deps = self._default_deps('actions', {})
            self.assertEqual(deps.private_names, ())
            self.assertFalse(deps.private_list_ok)

    def test_mac_half_reads_the_private_list_file(self):
        with mock.patch.object(runmod, 'read_private_names', return_value=(PRIVATE,)) as read:
            deps = self._default_deps('mac', {'FRESHNESS_PRIVATE_REPOS': OTHER_PRIVATE})
        read.assert_called_once_with()
        self.assertEqual(deps.private_names, (PRIVATE,))
        with mock.patch.object(runmod, 'read_private_names', return_value=()):
            self.assertFalse(self._default_deps('mac', {}).private_list_ok)

    def test_missing_and_unreadable_mac_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'private.txt')
            self.assertEqual(runmod.read_private_names(path), ())
            with open(path, 'wb') as handle:
                handle.write(b'\xff\xfe' + PRIVATE.encode() + b'\n')
            with self.assertRaises(runmod.RunError) as caught:
                runmod.read_private_names(path)
        self._assert_no_names(str(caught.exception))

    def test_actions_generated_file_with_a_private_name_plans_no_open_pr(self):
        """Issue #99 acceptance: the Actions half, given a private name in a PR file, plans no open_pr."""
        job, out, _ = self._route('actions', {'private_names': [PRIVATE]},
                                  ['clean text\n', 'see ' + PRIVATE + ' for details\n'])
        ops = sorted(a['op'] for a in job.actions)
        self.assertEqual(ops, ['open_issue', 'open_pr'])
        issue = [a for a in job.actions if a['op'] == 'open_issue'][0]
        self.assertNotIn('files', issue)
        self._assert_no_names(out, json.dumps(job.actions), json.dumps(job.state))

    def test_configured_clean_files_keep_open_pr(self):
        for half in runmod.HALVES:
            job, out, _ = self._route(half, {'private_names': [PRIVATE]}, ['clean text\n'])
            self.assertEqual([a['op'] for a in job.actions], ['open_pr'], half)
            self.assertNotIn('notice', out)

    def test_unavailable_list_routes_prs_to_issues_on_both_halves(self):
        for half in runmod.HALVES:
            job, out, _ = self._route(half, {}, ['clean text\n', 'more clean text\n'])
            self.assertEqual([a['op'] for a in job.actions], ['open_issue', 'open_issue'], half)
            for action in job.actions:
                self.assertNotIn('files', action)
                self.assertNotIn('branch', action)

    def test_routed_fallback_dedupes_against_open_items(self):
        found = _finding('s0')
        out = io.StringIO()
        fake = FakeGitHub(smod.empty_state())
        job = runmod.Run('actions', _deps(fake, 'actions', out=out))
        job.now = NOW
        job.load_state()
        job.items = [{'number': 7, 'state': 'open', 'is_pr': False,
                      'fingerprint': fmod.finding_fingerprint(found)}]
        job.findings = [found, dict(found)]
        with mock.patch.object(runmod.rmod, 'route', side_effect=lambda f, *a, **k: _pr_item(f, 'x\n')):
            job.route_findings()
        self.assertEqual(job.actions, [])

    def _age_job(self, deps_kw, items=()):
        out = io.StringIO()
        fake = FakeGitHub(smod.empty_state())
        job = runmod.Run('actions', _deps(fake, 'actions', out=out, **deps_kw))
        job.now = NOW
        job.load_state()
        job.items = list(items)
        job.rereview, job.age_skills, job.checked_skills = [], [], []
        return job, out

    def _age_actions(self, job, stale, advance):
        with mock.patch.object(age, 'stale_actions', return_value=stale), \
                mock.patch.object(age, 'advance_actions', return_value=advance):
            job.age_actions()

    def test_age_prs_follow_the_same_policy(self):
        clean, leaky = _age_pr('clean\n', 'a' * 64), _age_pr('see ' + PRIVATE + '\n', 'b' * 64)
        close = {'op': 'close', 'fingerprint': 'c' * 64, 'number': 3}

        job, out = self._age_job({'private_names': [PRIVATE]})
        self._age_actions(job, [close, dict(clean)], [dict(leaky)])
        self.assertEqual([a['op'] for a in job.actions], ['close', 'open_pr'])
        self.assertEqual([a['op'] for a in job.advance], ['open_issue'])
        self.assertNotIn('files', job.advance[0])
        self.assertNotIn('branch', job.advance[0])
        self.assertEqual(job.advance[0]['fingerprint'], 'b' * 64)
        self._assert_no_names(out, json.dumps(job.advance))

        job, out = self._age_job({})
        self._age_actions(job, [dict(clean)], [dict(clean, fingerprint='d' * 64)])
        self.assertEqual([a['op'] for a in job.actions + job.advance], ['open_issue', 'open_issue'])

    def test_age_fallback_dedupes_against_open_items(self):
        job, _ = self._age_job({}, items=[{'number': 9, 'state': 'open', 'is_pr': False, 'fingerprint': 'a' * 64}])
        self._age_actions(job, [_age_pr('clean\n', 'a' * 64)], [])
        self.assertEqual(job.actions, [])

    def test_list_added_later_opens_no_pr_beside_the_fallback_issue(self):
        fallback = {'number': 9, 'state': 'open', 'is_pr': False, 'fingerprint': 'a' * 64}
        job, _ = self._age_job({'private_names': [PRIVATE]}, items=[fallback])
        self._age_actions(job, [_age_pr('clean\n', 'a' * 64)], [_age_pr('clean\n', 'b' * 64)])
        self.assertEqual(job.actions, [])
        self.assertEqual([a['op'] for a in job.advance], ['open_pr'])

    def test_unconfigured_dry_run_prints_no_open_pr(self):
        fake = FakeGitHub(smod.empty_state())
        out = io.StringIO()
        with mock.patch.object(runmod.rmod, 'route', side_effect=lambda f, *a, **k: _pr_item(f, 'x\n')):
            ok, job, _ = _execute('actions', fake, dry_run=True, out=out)
        planned = [json.loads(line[len('planned: '):]) for line in out.getvalue().splitlines()
                   if line.startswith('planned: {')]
        self.assertTrue(planned)
        self.assertNotIn('open_pr', {p['op'] for p in planned})
        self.assertEqual(out.getvalue().count(runmod.PRIVATE_LIST_NOTICE['actions']), 1)
        self.assertEqual(fake.writes(), [])

    def test_notice_once_per_unconfigured_run_even_without_prs(self):
        for half, kw in (('actions', {}), ('mac', {'cli_run': FakeCli()})):
            out = io.StringIO()
            with mock.patch.object(runmod.Run, 'route_findings', lambda self: None):
                _execute(half, FakeGitHub(smod.empty_state()), out=out, **kw)
            self.assertEqual(out.getvalue().count(runmod.PRIVATE_LIST_NOTICE[half]), 1, half)
            out = io.StringIO()
            _execute(half, FakeGitHub(smod.empty_state()), out=out, private_names=[PRIVATE], **kw)
            self.assertNotIn(runmod.PRIVATE_LIST_NOTICE[half], out.getvalue())

    def test_configured_run_never_prints_or_persists_the_list(self):
        fake = FakeGitHub(smod.empty_state())
        out = io.StringIO()
        with mock.patch.object(runmod.rmod, 'route',
                               side_effect=lambda f, *a, **k: _pr_item(f, 'see %s\n' % PRIVATE)):
            _execute('actions', fake, out=out, private_names=[PRIVATE, OTHER_PRIVATE])
        self._assert_no_names(out.getvalue(), json.dumps(fake.written_state()),
                              json.dumps([b for _m, _p, b in fake.requests]))
        self.assertFalse([p for m, p, b in fake.requests if m == 'POST' and p.endswith('/pulls')])


class MacHalfTests(unittest.TestCase):
    def test_runs_the_cli_checks_and_announces(self):
        cli = FakeCli()
        sends = []
        state = smod.empty_state()
        state['heartbeats'] = {'actions': _beat(smod.iso(NOW - datetime.timedelta(hours=27)))}
        fake = FakeGitHub(state)
        with mock.patch.object(cli_checks, 'check_commands', wraps=cli_checks.check_commands) as commands, \
                mock.patch.object(cli_checks, 'check_cli_refs', wraps=cli_checks.check_cli_refs) as refs, \
                mock.patch.object(runmod.held_drift, 'check_held', wraps=runmod.held_drift.check_held) as held:
            ok, job, _ = _execute('mac', fake, cli_run=cli,
                                  notify_run=lambda argv, **k: sends.append(argv) or types.SimpleNamespace(returncode=0))
        self.assertTrue(ok, job.errors)
        self.assertEqual(sorted(c[0][0] for c in commands.call_args_list), sorted(_skill_folders()))
        self.assertEqual(sorted(c[0][0] for c in refs.call_args_list), sorted(_skill_folders()))
        self.assertTrue(held.called)
        self.assertIn(['claude', '--version'], cli.calls)
        for name in ('check_commands', 'check_cli_refs', 'check_cli_lag', 'check_held', 'announce'):
            self.assertIn(name, job.calls)
        for name in ('check_frontmatter', 'check_links', 'verify'):
            self.assertNotIn(name, job.calls)
        # FRS-16, reverse direction: the Mac raises heartbeat-actions, and part 7 sends it.
        self.assertIn('freshness-alert: heartbeat-actions: actions-run:actions', _opened_titles(fake))
        self.assertTrue(any('heartbeat-actions' in argv[-1] for argv in sends))
        written = fake.written_state()
        self.assertEqual(written['heartbeats']['mac']['result'], 'ok')
        self.assertEqual(written['heartbeats']['actions']['run_id'], 'r0')

    def test_fresh_actions_heartbeat_raises_nothing(self):
        state = smod.empty_state()
        state['heartbeats'] = {'actions': _beat(smod.iso(NOW - datetime.timedelta(hours=2)))}
        fake = FakeGitHub(state)
        ok, job, _ = _execute('mac', fake, cli_run=FakeCli())
        self.assertTrue(ok, job.errors)
        self.assertFalse([t for t in _opened_titles(fake) if 'heartbeat' in t])

    def test_announces_open_alert_issue_missing_from_state(self):
        """FRS-23: an open alert issue absent from state.alerts is still announced and recorded."""
        sends = []
        state = smod.empty_state()
        state['heartbeats'] = {'actions': _beat(smod.iso(NOW - datetime.timedelta(hours=2)))}
        alert = _item(41, 'dead-link', 'zz-demo')
        alert['title'] = 'freshness-alert: dead-link: zz-demo'
        alert['labels'] = [{'name': 'freshness-alert'}, {'name': 'dead-link'}]
        other = _item(42, 'stale', 'zz-other')
        other['labels'] = [{'name': 'freshness'}]
        fake = FakeGitHub(state, items=[alert, other])
        ok, job, _ = _execute('mac', fake, cli_run=FakeCli(),
                              notify_run=lambda argv, **k: sends.append(argv) or types.SimpleNamespace(returncode=0))
        self.assertTrue(ok, job.errors)
        self.assertTrue(any('/issues/41' in argv[-1] for argv in sends))
        self.assertFalse(any('/issues/42' in argv[-1] for argv in sends))
        written = fake.written_state()['alerts']
        entry = written[fmod.fingerprint('dead-link', 'zz-demo')]
        self.assertTrue(entry['announced'] is True)
        self.assertEqual(entry['kind'], 'dead-link')
        self.assertEqual(entry['issue'], 41)
        self.assertNotIn(fmod.fingerprint('stale', 'zz-other'), written)

    def test_mac_results_feed_the_advance_rule(self):
        fake = FakeGitHub()
        _execute('mac', fake, cli_run=FakeCli())
        results = fake.written_state()['results']
        self.assertEqual(sorted(results), sorted(_skill_folders()))
        entry = results['zz-canary']
        self.assertEqual(entry['mac_run'], 'mac-1')
        self.assertEqual(entry['mac_at'], smod.iso(NOW))


CONSUMER = 'kennylhilljr/pr-review-bots'
UNREACHABLE = 'kennylhilljr/consumer-two'


class FakeConsumers:
    """The anonymous, read-only consumer transport: open PRs by repo; a missing repo answers 404."""

    def __init__(self, prs=None, fail=()):
        self.prs = dict(prs or {})
        self.fail = set(fail)
        self.requests = []

    def __call__(self, method, path, body):
        self.requests.append((method, path))
        if method != 'GET':
            raise ghmod.RefusedWrite('refused: read only')
        repo = path.split('/repos/', 1)[1].split('/pulls?', 1)[0]
        if repo in self.fail:
            raise ghmod.NetworkError('network error: URLError')
        if repo not in self.prs:
            return 404, {'message': 'Not Found'}
        return 200, [{'number': n, 'state': 'open', 'head': {'ref': runmod.BUMP_BRANCH}} for n in self.prs[repo]]


class BumpWatchTests(unittest.TestCase):
    """BMP-5: an open bump PR in a consumer feeds the `consumer-bump-pr` dwell row."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)
        self._consumers(CONSUMER)

    def _consumers(self, *repos):
        with open(os.path.join(self.root, 'consumers.json'), 'w') as handle:
            json.dump({'version': 1, 'consumers': [{'repo': r, 'path': '.agents/skills/shared', 'stage': 'canary'}
                                                    for r in repos]}, handle)

    def _job(self, transport, state=None, milestone='M5', out=None):
        fake = FakeGitHub(state if state is not None else smod.empty_state())
        deps = _deps(fake, 'actions', consumer_transport=transport, out=out)
        job = runmod.Run('actions', deps, root=self.root)
        job.now = NOW
        job.load_state()
        job.config = dict(job.config, milestone=milestone)
        return job

    def _seen_state(self, key, days):
        state = smod.empty_state()
        state[runmod.BUMP_KEY] = {'prs': {key: smod.iso(NOW - datetime.timedelta(days=days))}, 'unreachable': {}}
        return state

    def test_open_bump_pr_past_seven_days_alerts_at_m5(self):
        transport = FakeConsumers({CONSUMER: [7]})
        job = self._job(transport, self._seen_state(CONSUMER + '#7', 8))
        job.bump_watch()
        self.assertEqual([(a['kind'], a['subject']) for a in job.alerts],
                         [('dwell', 'consumer-bump-pr:%s#7' % CONSUMER)])
        self.assertIn('check_dwell', job.calls)
        method, path = transport.requests[0]
        self.assertEqual(method, 'GET')
        self.assertIn('/repos/%s/pulls?' % CONSUMER, path)
        self.assertIn('state=open', path)
        self.assertIn('head=kennylhilljr%3Askills%2Fbump-shared', path)

    def test_no_alert_before_m5(self):
        job = self._job(FakeConsumers({CONSUMER: [7]}), self._seen_state(CONSUMER + '#7', 8), milestone='M4')
        job.bump_watch()
        self.assertEqual(job.alerts, [])
        self.assertIn(CONSUMER + '#7', job.state[runmod.BUMP_KEY]['prs'])

    def test_a_new_pr_starts_its_clock_and_does_not_alert(self):
        job = self._job(FakeConsumers({CONSUMER: [9]}))
        job.bump_watch()
        self.assertEqual(job.alerts, [])
        self.assertEqual(job.state[runmod.BUMP_KEY]['prs'], {CONSUMER + '#9': smod.iso(NOW)})

    def test_a_closed_pr_is_dropped_from_state(self):
        job = self._job(FakeConsumers({CONSUMER: []}), self._seen_state(CONSUMER + '#7', 8))
        job.bump_watch()
        self.assertEqual(job.alerts, [])
        self.assertEqual(job.state[runmod.BUMP_KEY]['prs'], {})

    def test_an_unreachable_consumer_is_recorded_not_fatal(self):
        self._consumers(CONSUMER, UNREACHABLE)
        state = self._seen_state(UNREACHABLE + '#3', 8)
        out = io.StringIO()
        job = self._job(FakeConsumers({CONSUMER: [7]}, fail={UNREACHABLE}), state, out=out)
        job.bump_watch()
        watch = job.state[runmod.BUMP_KEY]
        self.assertEqual(watch['unreachable'], {UNREACHABLE: smod.iso(NOW)})
        self.assertIn(CONSUMER + '#7', watch['prs'])
        # The last known PR keeps its clock and its alert while the read fails.
        self.assertEqual([a['subject'] for a in job.alerts], ['consumer-bump-pr:%s#3' % UNREACHABLE])
        self.assertFalse(job.failed)
        self.assertIn('cannot read the open PRs of %s' % UNREACHABLE, out.getvalue())

    def test_a_404_consumer_counts_as_unreachable(self):
        job = self._job(FakeConsumers({}))
        job.bump_watch()
        self.assertEqual(job.state[runmod.BUMP_KEY]['unreachable'], {CONSUMER: smod.iso(NOW)})
        job.deps.consumer_transport = FakeConsumers({CONSUMER: []})
        job.bump_watch()
        self.assertEqual(job.state[runmod.BUMP_KEY]['unreachable'], {})

    def test_a_consumer_removed_from_consumers_json_is_forgotten(self):
        self._consumers()
        job = self._job(FakeConsumers({}), self._seen_state(CONSUMER + '#7', 8))
        job.bump_watch()
        self.assertEqual(job.state[runmod.BUMP_KEY]['prs'], {})
        self.assertEqual(job.alerts, [])

    def test_the_whole_run_opens_one_alert_issue_and_never_writes_to_a_consumer(self):
        state = self._seen_state(CONSUMER + '#7', 8)
        state.setdefault('heartbeats', {})['mac'] = _beat(smod.iso(NOW))
        fake = FakeGitHub(state)
        transport = FakeConsumers({CONSUMER: [7]})
        with mock.patch.object(runmod.Run, '_consumer_repos', return_value=[CONSUMER]):
            ok, job, _deps_ = _execute('actions', fake, consumer_transport=transport)
        self.assertTrue(ok, job.errors)
        titles = [t for t in _opened_titles(fake) if 'consumer-bump-pr' in t]
        self.assertEqual(titles, [amod.alert_title('dwell', 'consumer-bump-pr:%s#7' % CONSUMER)])
        self.assertEqual({m for m, _p in transport.requests}, {'GET'})

    def test_default_deps_read_consumers_anonymously_and_read_only(self):
        with mock.patch.object(runmod, 'read_excluded', return_value=set()):
            deps = runmod.default_deps('actions', dry_run=False, environ={'FRESHNESS_TOKEN': 'x'},
                                       clock=lambda: NOW)
        with mock.patch.object(runmod.urllib.request, 'urlopen', side_effect=AssertionError('no network')):
            with self.assertRaises(ghmod.RefusedWrite):
                deps.consumer_transport('POST', '/repos/%s/pulls' % CONSUMER, {})
        self.assertIsNone(_deps(FakeGitHub(), 'actions').consumer_transport)


class ConfigTests(unittest.TestCase):
    def test_tracked_config_matches_the_module_defaults(self):
        config = runmod.load_config()
        self.assertEqual(config['description_collision_threshold'], checks.DEFAULT_THRESHOLD)
        self.assertEqual(config['link_min_gap_hours'], 20)
        self.assertEqual(config['issues_per_day'], amod.ISSUES_PER_DAY)
        self.assertEqual(config['ops_messages_per_day'], amod.OPS_PER_DAY)
        self.assertEqual(config['classifier_calls_per_day'], cmod.CALLS_PER_DAY)
        self.assertEqual(config['advance_policy'], age.DEFAULT_POLICY)
        for row in dwell.LIMITS:
            unit = 'max_runs' if 'max_runs' in row else 'max_hours'
            self.assertEqual(config['dwell_limits'][row['state']], {unit: row[unit]}, row['state'])

    def test_overrides_are_applied_and_restored(self):
        config = runmod.load_config()
        config = dict(config, issues_per_day=2, classifier_calls_per_day=3,
                      dwell_limits=dict(config['dwell_limits'], **{'mac-job': {'max_hours': 30}}))
        previous = runmod.apply_config(config)
        try:
            self.assertEqual(amod.ISSUES_PER_DAY, 2)
            self.assertEqual(cmod.CALLS_PER_DAY, 3)
            self.assertEqual(dwell.limit('mac-job')['max_hours'], 30)
        finally:
            runmod.restore_config(previous)
        self.assertEqual(amod.ISSUES_PER_DAY, 5)
        self.assertEqual(cmod.CALLS_PER_DAY, 10)
        self.assertEqual(dwell.limit('mac-job')['max_hours'], 26)

    def test_bad_config_is_refused(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        config = runmod.load_config()
        del config['dwell_limits']['re-review']
        path = os.path.join(tmp, 'config.json')
        with open(path, 'w', encoding='utf-8') as handle:
            json.dump(config, handle)
        with self.assertRaises(runmod.RunError):
            runmod.load_config(path)


class CredentialTests(unittest.TestCase):
    KEY = ('-----BEGIN RSA ' + 'PRIVATE KEY-----\nfake\n-----END RSA ' + 'PRIVATE KEY-----\n').encode()

    def test_live_run_without_a_token_fails_before_any_request(self):
        with self.assertRaises(runmod.RunError) as caught:
            runmod.default_deps('actions', dry_run=False, environ={})
        self.assertIn('FRESHNESS_TOKEN', str(caught.exception))

    def test_jwt_and_installation_token(self):
        signed = []

        def sign(key, data):
            signed.append((key, data))
            return b'sig'
        calls = []

        def api(method, path, bearer, body=None):
            calls.append((method, path, body))
            if path == '/app':
                return 200, {'slug': 'skills-freshness'}
            return 201, {'token': 'minted'}
        config = {'keychain_service': 'svc', 'app_id': '42', 'installation_id': '7'}
        token, login = runmod.mint_installation_token(config, NOW, key_reader=lambda s: self.KEY, sign=sign,
                                                      api=api)
        self.assertEqual((token, login), ('minted', BOT))
        header, payload, sig = signed[0][1].decode().split('.') + ['']
        claims = json.loads(runmod.base64.urlsafe_b64decode(payload + '=='))
        self.assertEqual(claims['iss'], '42')
        self.assertLessEqual(claims['exp'] - claims['iat'], 600)
        self.assertEqual(calls[1][1], '/app/installations/7/access_tokens')
        self.assertEqual(calls[1][2]['repositories'], ['skills-catalog'])
        self.assertEqual(calls[1][2]['permissions'],
                         {'contents': 'write', 'issues': 'write', 'pull_requests': 'write'})

    def test_mint_reports_the_token_expiry(self):
        def api(method, path, bearer, body=None):
            if path == '/app':
                return 200, {'slug': 'skills-freshness'}
            return 201, {'token': 'minted', 'expires_at': '2026-12-19T12:37:09Z'}
        config = {'keychain_service': 'svc', 'app_id': '42', 'installation_id': '7'}
        token, login, expires = runmod.mint_installation_token_expiring(
            config, NOW, key_reader=lambda s: self.KEY, sign=lambda k, d: b'sig', api=api)
        self.assertEqual((token, login), ('minted', BOT))
        self.assertEqual(expires, datetime.datetime(2026, 12, 19, 12, 37, 9, tzinfo=datetime.timezone.utc))

        def api_no_expiry(method, path, bearer, body=None):
            return (200, {'slug': 'skills-freshness'}) if path == '/app' else (201, {'token': 'minted'})
        _, _, expires = runmod.mint_installation_token_expiring(
            config, NOW, key_reader=lambda s: self.KEY, sign=lambda k, d: b'sig', api=api_no_expiry)
        self.assertEqual(expires, NOW + datetime.timedelta(seconds=runmod.TOKEN_FALLBACK_LIFETIME))

    def _source(self, start, mint):
        clock = {'now': start}
        source = runmod.RenewingToken(mint, lambda: clock['now'], 'tok-1', start + datetime.timedelta(hours=1))
        return source, clock

    def test_a_run_longer_than_the_token_lifetime_still_writes_state(self):
        """Regression: the first eval night ran two hours and its state write got 401 Bad credentials."""
        start = NOW
        minted = []

        def mint(at):
            minted.append(at)
            return 'tok-%d' % (len(minted) + 1), at + datetime.timedelta(hours=1)
        source, clock = self._source(start, mint)
        github_side = {'valid': {'tok-1'}}
        sent = []

        def make(token_source):
            def transport(method, path, body):
                token = token_source()
                sent.append(token)
                return (200, {}) if token in github_side['valid'] else (401, None)
            return transport
        transport = runmod.renewing_transport(source, make=make)
        self.assertEqual(transport('GET', '/x', None)[0], 200)
        self.assertEqual(minted, [])
        # Two hours later GitHub no longer accepts tok-1 (it expired after one).
        clock['now'] = start + datetime.timedelta(hours=2)
        github_side['valid'] = {'tok-2'}
        self.assertEqual(transport('PATCH', '/git/refs/heads/freshness-state', {'sha': 'x'})[0], 200)
        self.assertEqual(sent[-1], 'tok-2')
        self.assertEqual(len(minted), 1)

    def test_the_token_is_renewed_before_it_expires(self):
        minted = []

        def mint(at):
            minted.append(at)
            return 'tok-2', at + datetime.timedelta(hours=1)
        source, clock = self._source(NOW, mint)
        clock['now'] = NOW + datetime.timedelta(minutes=49)
        self.assertEqual(source(), 'tok-1')
        clock['now'] = NOW + datetime.timedelta(minutes=51)
        self.assertEqual(source(), 'tok-2')
        self.assertEqual(source(), 'tok-2')
        self.assertEqual(len(minted), 1)
        self.assertEqual(source.issued(), ['tok-1', 'tok-2'])

    def test_a_401_is_retried_once_with_a_new_token(self):
        source, _ = self._source(NOW, lambda at: ('tok-2', at + datetime.timedelta(hours=1)))
        sent = []

        def make(token_source):
            def transport(method, path, body):
                sent.append(token_source())
                return 401, None
            return transport
        status, _ = runmod.renewing_transport(source, make=make)('GET', '/x', None)
        self.assertEqual(status, 401)
        self.assertEqual(sent, ['tok-1', 'tok-2'])

    def test_a_failed_renewal_keeps_a_valid_token_and_raises_after_expiry(self):
        def mint(at):
            raise runmod.RunError('installation token request failed (status 502)')
        source, clock = self._source(NOW, mint)
        clock['now'] = NOW + datetime.timedelta(minutes=55)
        self.assertEqual(source(), 'tok-1')
        clock['now'] = NOW + datetime.timedelta(minutes=61)
        with self.assertRaises(ghmod.GitHubError) as caught:
            source()
        self.assertNotIn('tok-1', str(caught.exception))

    def test_the_live_mac_half_wires_the_renewing_token(self):
        """`default_deps` gives the Mac half's GitHub a transport that re-mints, not one fixed token."""
        clock = {'now': NOW}
        mints = []

        def mint(config, at):
            mints.append(at)
            return 'tok-%d' % len(mints), BOT, at + datetime.timedelta(hours=1)
        sent = []

        def urlopen(request, timeout):
            sent.append(request.get_header('Authorization'))
            if request.get_header('Authorization') != 'Bearer tok-%d' % len(mints):
                raise runmod.urllib.error.HTTPError(request.full_url, 401, 'Bad credentials', {}, io.BytesIO(b''))
            return contextlib.nullcontext(mock.Mock(status=200, read=lambda: b'{"object": {"sha": "s"}}'))
        with mock.patch.object(runmod, 'read_excluded', return_value=set()), \
                mock.patch.object(runmod, 'load_local_config', return_value={}), \
                mock.patch.object(runmod, 'read_private_names', return_value=()), \
                mock.patch.object(runmod, 'load_config', return_value={}), \
                mock.patch.object(runmod.emod, 'eval_models', return_value={}), \
                mock.patch.object(runmod, 'mint_installation_token_expiring', side_effect=mint), \
                mock.patch('urllib.request.urlopen', side_effect=urlopen):
            deps = runmod.default_deps('mac', dry_run=False, environ={}, clock=lambda: clock['now'])
            self.assertEqual(deps.github.bot_login, BOT)
            deps.github._transport('GET', '/repos/o/r/git/ref/heads/freshness-state', None)
            clock['now'] = NOW + datetime.timedelta(hours=2)
            status, _ = deps.github._transport('PATCH', '/repos/o/r/git/refs/heads/freshness-state', {'sha': 's'})
        self.assertEqual(status, 200)
        self.assertEqual(sent, ['Bearer tok-1', 'Bearer tok-2'])

    def test_an_explicit_token_is_used_as_is(self):
        with mock.patch.object(runmod, 'read_excluded', return_value=set()), \
                mock.patch.object(runmod, 'mint_installation_token_expiring',
                                  side_effect=AssertionError('no mint with FRESHNESS_TOKEN')):
            deps = runmod.default_deps('actions', dry_run=False,
                                       environ={'FRESHNESS_TOKEN': 'given', 'FRESHNESS_BOT_LOGIN': BOT},
                                       clock=lambda: NOW)
        self.assertEqual(deps.github._token, 'given')

    def test_github_errors_redact_every_renewed_token(self):
        source, clock = self._source(NOW, lambda at: ('tok-2', at + datetime.timedelta(hours=1)))
        clock['now'] = NOW + datetime.timedelta(hours=2)
        source()
        gh = ghmod.GitHub('o/r', source, transport=lambda m, p, b: (200, {}))
        self.assertEqual(gh._clean('a tok-1 b tok-2'), 'a [token] b [token]')
        plain = ghmod.GitHub('o/r', lambda: 'tok-3', transport=lambda m, p, b: (200, {}))
        self.assertEqual(plain._clean('a tok-3'), 'a tok-3')

    def test_mint_error_never_holds_the_key(self):
        config = {'keychain_service': 'svc', 'app_id': '42', 'installation_id': '7'}
        with self.assertRaises(runmod.RunError) as caught:
            runmod.mint_installation_token(config, NOW, key_reader=lambda s: self.KEY,
                                           sign=lambda k, d: b'sig', api=lambda *a, **k: (401, None))
        self.assertNotIn('PRIVATE', str(caught.exception))

    def test_openssl_gets_the_key_through_a_pipe(self):
        seen = {}

        def run(argv, **kwargs):
            fd = kwargs['pass_fds'][0]
            seen['argv'] = argv
            seen['key'] = os.read(fd, 4096)
            return types.SimpleNamespace(returncode=0, stdout=b'sig')
        self.assertEqual(runmod.openssl_sign(self.KEY, b'data', run=run), b'sig')
        self.assertEqual(seen['argv'][:4], ['openssl', 'dgst', '-sha256', '-sign'])
        self.assertTrue(seen['argv'][4].startswith('/dev/fd/'))
        self.assertEqual(seen['key'], self.KEY)
        self.assertNotIn(self.KEY.decode(), ' '.join(seen['argv']))

    def test_keychain_lookup(self):
        def run(argv, **kwargs):
            self.assertEqual(argv, ['security', 'find-generic-password', '-s', 'svc', '-w'])
            return types.SimpleNamespace(returncode=0, stdout=self.KEY)
        self.assertEqual(runmod.keychain_key('svc', run=run), self.KEY)
        # macOS prints a multi-line password (a PEM key) as hex.
        def hexed(argv, **kwargs):
            return types.SimpleNamespace(returncode=0, stdout=self.KEY.hex().encode() + b'\n')
        self.assertEqual(runmod.keychain_key('svc', run=hexed), self.KEY)
        with self.assertRaises(runmod.RunError):
            runmod.keychain_key('svc', run=lambda argv, **k: types.SimpleNamespace(returncode=44, stdout=b''))


class FetcherTests(unittest.TestCase):
    def test_text_fetch_names_an_oversize_response(self):
        # A page over the cap used to be cut and then fail as "response is not JSON".
        class Response:
            status = 200

            def __init__(self, body):
                self.body = body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, n=-1):
                return self.body if n < 0 else self.body[:n]

        fetch = runmod.make_fetch_text()
        with mock.patch.object(runmod, 'TEXT_MAX_BYTES', 4), \
                mock.patch('urllib.request.urlopen', return_value=Response(b'[1,2]')):
            with self.assertRaisesRegex(ValueError, 'response over'):
                fetch('https://api.github.com/x')
        with mock.patch.object(runmod, 'TEXT_MAX_BYTES', 5), \
                mock.patch('urllib.request.urlopen', return_value=Response(b'[1,2]')):
            self.assertEqual(fetch('https://api.github.com/x'), (200, '[1,2]'))

    def test_link_fetch_falls_back_to_get_and_keeps_the_location(self):
        methods = []

        class Response:
            def __init__(self, status, location=None):
                self.status = status
                self.headers = {'Location': location} if location else {}

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        class Opener:
            def open(self, request, timeout):
                methods.append((request.get_method(), timeout, request.get_header('User-agent')))
                if request.get_method() == 'HEAD':
                    return Response(405)
                return Response(301, 'https://example.org/new')
        self.assertEqual(runmod.fetch_link('https://example.org/old', opener=Opener()),
                         (301, 'https://example.org/new'))
        self.assertEqual([m[0] for m in methods], ['HEAD', 'GET'])
        self.assertEqual(methods[0][1], 10)
        self.assertEqual(methods[0][2], 'skills-catalog-freshness')


def _load_installer():
    path = os.path.join(ROOT, 'tools', 'install-freshness-agent')
    loader = importlib.machinery.SourceFileLoader('install_freshness_agent', path)
    spec = importlib.util.spec_from_loader('install_freshness_agent', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_installer()
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home)

    def test_prints_without_writing(self):
        out = io.StringIO()
        code = self.mod.main([], home=self.home, uid=501, out=out)
        self.assertEqual(code, 0)
        text = out.getvalue()
        plist = os.path.join(self.home, 'Library', 'LaunchAgents', 'com.kennylhilljr.skills-freshness.plist')
        self.assertIn('launchctl bootstrap gui/501 ' + plist, text)
        self.assertIn('<string>freshness.run</string>', text)
        self.assertIn('<string>mac</string>', text)
        self.assertIn('<key>Hour</key>\n    <integer>6</integer>', text)
        self.assertIn('<key>Minute</key>\n    <integer>30</integer>', text)
        self.assertIn(os.path.join(self.home, 'Library', 'Logs', 'skills-freshness'), text)
        self.assertNotIn('@ROOT@', text)
        self.assertEqual(os.listdir(self.home), [])

    def test_write_puts_the_plist_in_launch_agents_and_never_runs_launchctl(self):
        out = io.StringIO()
        with mock.patch('subprocess.run', side_effect=AssertionError('no launchctl')), \
                mock.patch('os.system', side_effect=AssertionError('no launchctl')):
            code = self.mod.main(['--write'], home=self.home, uid=501, out=out)
        self.assertEqual(code, 0)
        plist = os.path.join(self.home, 'Library', 'LaunchAgents', 'com.kennylhilljr.skills-freshness.plist')
        with open(plist, encoding='utf-8') as handle:
            text = handle.read()
        self.assertIn('<string>%s</string>' % ROOT, text)
        self.assertTrue(os.path.isdir(os.path.join(self.home, 'Library', 'Logs', 'skills-freshness')))
        self.assertIn('launchctl bootstrap gui/501', out.getvalue())


if __name__ == '__main__':
    unittest.main()
