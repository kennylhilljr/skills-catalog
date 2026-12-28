"""Tests of the iwb stage watch and the issue cap until the pipeline is proven (PIP-3, PIP-4).

Everything outside the repository is a fake, as in tests/test_freshness_run.py.
"""

import datetime
import json
import os
import shutil
import tempfile
import unittest

from freshness import alerts as amod
from freshness import dwell
from freshness import finding as fmod
from freshness import run as runmod
from freshness import state as smod
from tests.test_freshness_run import BOT, NOW, REPO, FakeGitHub, _deps


def _iso(when):
    return smod.iso(when)


def _ago(**kw):
    return _iso(NOW - datetime.timedelta(**kw))


class EventsGitHub(FakeGitHub):
    """FakeGitHub that also answers `GET /issues/<n>/events` from `events[n]`."""

    def __init__(self, state=None, items=(), events=None):
        super().__init__(state, items)
        self.events = events or {}
        self.event_reads = []
        self.fail_comments = False

    def __call__(self, method, path, body):
        rel = path[len('/repos/' + REPO):]
        if method == 'GET' and rel.startswith('/issues/') and '/events' in rel:
            number = int(rel.split('/')[2])
            self.requests.append((method, path, body))
            self.event_reads.append(number)
            return 200, (self.events.get(number, []) if 'page=1' in rel else [])
        if method == 'POST' and rel.endswith('/comments') and self.fail_comments:
            self.requests.append((method, path, body))
            return 500, {'message': 'boom'}
        return super().__call__(method, path, body)


def _label_event(name, when, event='labeled'):
    return {'event': event, 'label': {'name': name}, 'created_at': when}


def _issue(number, labels, created_at, kind='finding'):
    return {'number': number, 'state': 'open', 'is_pr': False, 'created_at': created_at,
            'fingerprint': fmod.fingerprint(kind, str(number)), 'labels': list(labels), 'title': 't%d' % number}


def _job(state=None, items=(), events=None, now=NOW, **config):
    fake = EventsGitHub(state if state is not None else smod.empty_state(), events=events)
    job = runmod.Run('actions', _deps(fake, 'actions', clock=lambda: now))
    job.now = now
    job.load_state()
    job.items = list(items)
    job.advance = []
    job.config = dict(job.config, **config)
    return job, fake


def _pip3_comments(actions):
    return [a for a in actions if a['op'] == 'comment' and '(PIP-3)' in a['body']]


def _opened(actions):
    return [a for a in actions if a['op'] == 'open_issue']


class StageWatchTests(unittest.TestCase):
    def test_stuck_in_planned_alerts_and_comments_once(self):
        """PIP-3: 4 days in `bot:planned` raise one dwell alert and one comment; a second run adds neither."""
        planned_at = _ago(days=4)
        issue = _issue(70, ['freshness', 'bot:planned'], _ago(days=6))
        events = {70: [_label_event('freshness', _ago(days=6)), _label_event('bot:queued', _ago(days=5)),
                       _label_event('bot:queued', planned_at, 'unlabeled'),
                       _label_event('bot:planned', planned_at)]}
        job, fake = _job(items=[issue], events=events)
        job.stage_watch()
        job.plan_alerts()
        job._apply(job.actions)
        self.assertEqual(fake.event_reads, [70])
        self.assertEqual([a['subject'] for a in job.alerts], ['freshness-issue-unpicked:70'])
        self.assertEqual(job.alerts[0]['kind'], 'dwell')
        comments = _pip3_comments(job.actions)
        self.assertEqual(len(comments), 1)
        self.assertEqual(comments[0]['number'], 70)
        self.assertEqual(comments[0]['body'],
                         'freshness: no iwb stage progress since %s (PIP-3)' % planned_at[:10])
        alert_issues = _opened(job.actions)
        self.assertEqual(len(alert_issues), 1)
        self.assertIn(amod.ALERT_LABEL, alert_issues[0]['labels'])

        alert_fp = fmod.fingerprint('dwell', 'freshness-issue-unpicked:70')
        alert_item = {'number': 71, 'state': 'open', 'is_pr': False, 'created_at': _iso(NOW),
                      'fingerprint': alert_fp, 'labels': [amod.ALERT_LABEL, 'dwell'], 'title': 'a'}
        later = NOW + datetime.timedelta(hours=1)
        job2, _ = _job(state=job.state, items=[issue, alert_item], events=events, now=later)
        job2.stage_watch()
        job2.plan_alerts()
        self.assertEqual(len(job2.alerts), 1, 'the condition still holds')
        self.assertEqual(_pip3_comments(job2.actions), [])
        self.assertEqual(_opened(job2.actions), [])
        self.assertEqual([a for a in job2.actions if a.get('number') == 70], [])

    def test_never_picked_up_alerts_and_recent_pickup_does_not(self):
        """PIP-3: unpicked for 4 days alerts; picked up yesterday does not."""
        unpicked = _issue(80, ['upstream-change'], _ago(days=4))
        recent = _issue(81, ['freshness', 'bot:queued'], _ago(days=10))
        events = {80: [_label_event('upstream-change', _ago(days=4))],
                  81: [_label_event('bot:queued', _ago(days=1))]}
        job, _ = _job(items=[unpicked, recent], events=events)
        job.stage_watch()
        self.assertEqual([a['subject'] for a in job.alerts], ['freshness-issue-unpicked:80'])
        self.assertEqual([a['number'] for a in _pip3_comments(job.actions)], [80])

    def test_needs_kenny_stop_and_unwatched_issues_are_skipped(self):
        """PIP-3: `bot:needs-kenny` and `bot:stop` issues, PRs and other labels are not watched."""
        old = _ago(days=10)
        items = [_issue(90, ['freshness', 'bot:needs-kenny'], old),
                 _issue(91, ['lesson', 'bot:stop'], old),
                 _issue(92, [amod.ALERT_LABEL, 'dwell'], old),
                 dict(_issue(93, ['freshness'], old), is_pr=True)]
        job, fake = _job(items=items)
        job.stage_watch()
        self.assertEqual(job.alerts, [])
        self.assertEqual(job.actions, [])
        self.assertEqual(fake.event_reads, [])

    def test_lesson_issue_is_watched(self):
        job, _ = _job(items=[_issue(95, ['lesson'], _ago(days=5))])
        job.stage_watch()
        self.assertEqual([a['subject'] for a in job.alerts], ['freshness-issue-unpicked:95'])

    def test_stage_change_after_the_comment_rearms_it(self):
        """PIP-3: a new stage clears the record; getting stuck again comments again."""
        issue = _issue(60, ['freshness', 'bot:approved'], _ago(days=20))
        first = {60: [_label_event('bot:planned', _ago(days=10))]}
        job, _ = _job(items=[issue], events=first)
        job.stage_watch()
        self.assertEqual(len(_pip3_comments(job.actions)), 1)
        job._apply(job.actions)
        second = {60: first[60] + [_label_event('bot:approved', _ago(days=4))]}
        job2, _ = _job(state=job.state, items=[issue], events=second)
        job2.stage_watch()
        self.assertEqual(len(_pip3_comments(job2.actions)), 1)
        self.assertNotIn('60', job2.state[runmod.STAGE_KEY], 'the old record is dropped')
        job2._apply(job2.actions)
        self.assertEqual(job2.state[runmod.STAGE_KEY]['60']['since'], _ago(days=4))

    def test_closed_issue_drops_its_record(self):
        issue = _issue(61, ['freshness'], _ago(days=5))
        job, _ = _job(items=[issue])
        job.stage_watch()
        job._apply(job.actions)
        self.assertIn('61', job.state[runmod.STAGE_KEY])
        job2, _ = _job(state=job.state, items=[])
        job2.stage_watch()
        self.assertEqual(job2.state[runmod.STAGE_KEY], {})

    def test_failed_comment_is_planned_again(self):
        """PIP-3: a PIP-3 comment that did not land is not recorded, so the next run posts it."""
        issue = _issue(63, ['freshness'], _ago(days=5))
        job, fake = _job(items=[issue])
        fake.fail_comments = True
        job.stage_watch()
        job._apply(job.actions)
        self.assertEqual(job.state[runmod.STAGE_KEY], {})
        self.assertTrue(job.failed)
        job2, _ = _job(state=job.state, items=[issue])
        job2.stage_watch()
        self.assertEqual(len(_pip3_comments(job2.actions)), 1)
        job2._apply(job2.actions)
        self.assertEqual(job2.state[runmod.STAGE_KEY]['63']['since'], issue['created_at'])
        job3, _ = _job(state=job2.state, items=[issue])
        job3.stage_watch()
        self.assertEqual(_pip3_comments(job3.actions), [])

    def test_before_m5_nothing_is_read(self):
        job, fake = _job(items=[_issue(62, ['freshness'], _ago(days=5))], milestone='M4')
        job.stage_watch()
        self.assertEqual((job.alerts, job.actions, fake.event_reads), ([], [], []))

    def test_no_code_answer_is_not_stuck(self):
        """PIP-3: the false alarm on issue #303, where iwb answered `bot:no-code`, is gone: no alert, comment or event read."""
        issue = _issue(303, ['freshness', 'bot:no-code'], _ago(days=5))
        events = {303: [_label_event('bot:queued', _ago(days=5)), _label_event('bot:no-code', _ago(days=4)),
                        _label_event('bot:queued', _ago(days=4), 'unlabeled')]}
        job, fake = _job(items=[issue], events=events)
        job.stage_watch()
        self.assertEqual(job.alerts, [])
        self.assertEqual(job.actions, [])
        self.assertEqual(fake.event_reads, [])

    def test_no_code_answer_drops_an_old_record(self):
        """PIP-3: an issue stuck before it was answered `bot:no-code` (the #304 case) loses its stage_watch record."""
        queued = _issue(304, ['freshness', 'bot:queued'], _ago(days=5))
        events = {304: [_label_event('bot:queued', _ago(days=5))]}
        job, _ = _job(items=[queued], events=events)
        job.stage_watch()
        job._apply(job.actions)
        self.assertIn('304', job.state[runmod.STAGE_KEY])
        answered = _issue(304, ['freshness', 'bot:no-code'], _ago(days=5))
        job2, _ = _job(state=job.state, items=[answered], events=events)
        job2.stage_watch()
        self.assertEqual(job2.alerts, [])
        self.assertEqual(job2.actions, [])
        self.assertEqual(job2.state[runmod.STAGE_KEY], {})


class IssueCapTests(unittest.TestCase):
    def _finding_issue(self, n, label='freshness'):
        return {'op': 'open_issue', 'fingerprint': fmod.fingerprint('finding', 'cap-%d' % n),
                'title': 'fix cap-%d' % n, 'body': 'b', 'labels': [label]}

    def _storm(self, actions):
        return [a for a in _opened(actions) if a['title'].startswith('freshness-alert: storm:')]

    def test_unproven_folds_the_fourth_new_issue_into_the_storm(self):
        """PIP-4: with `pipeline_proven` false, the 4th new issue of a day goes into the storm issue."""
        job, _ = _job(pipeline_proven=False)
        job.actions = [self._finding_issue(n, 'upstream-change' if n == 2 else 'freshness') for n in range(4)]
        job.plan_alerts()
        kept = [a['title'] for a in _opened(job.actions) if not a['title'].startswith('freshness-alert')]
        self.assertEqual(kept, ['fix cap-0', 'fix cap-1', 'fix cap-2'])
        storm = self._storm(job.actions)
        self.assertEqual(len(storm), 1)
        self.assertIn('- freshness: fix cap-3', storm[0]['body'])
        self.assertEqual(job.state['issues']['opened'], 3)

    def test_unproven_cap_is_shared_with_alert_issues(self):
        """PIP-4: 2 finding issues and 2 alerts make 3 issues and a storm listing the 4th."""
        job, _ = _job(pipeline_proven=False)
        job.actions = [self._finding_issue(n) for n in range(2)]
        job.alerts = [{'kind': 'dwell', 'subject': 're-review:s%d' % n, 'evidence': 'e'} for n in range(2)]
        job.plan_alerts()
        titles = [a['title'] for a in _opened(job.actions)]
        self.assertEqual(len([t for t in titles if not t.startswith('freshness-alert: storm')]), 3)
        self.assertEqual(len(self._storm(job.actions)), 1)
        self.assertEqual(amod.ISSUES_PER_DAY, 5, 'the module default is restored')

    def test_cap_carries_over_runs_of_the_same_day(self):
        job, _ = _job(pipeline_proven=False)
        job.actions = [self._finding_issue(n) for n in range(2)]
        job.plan_alerts()
        job2, _ = _job(state=job.state, pipeline_proven=False)
        job2.actions = [self._finding_issue(n) for n in range(2, 4)]
        job2.plan_alerts()
        kept = [a['title'] for a in _opened(job2.actions) if not a['title'].startswith('freshness-alert')]
        self.assertEqual(kept, ['fix cap-2'])
        self.assertEqual(len(self._storm(job2.actions)), 1)

    def test_advance_issues_count_too(self):
        job, _ = _job(pipeline_proven=False)
        job.actions = [self._finding_issue(n) for n in range(3)]
        job.advance = [self._finding_issue(9)]
        job.plan_alerts()
        self.assertEqual(job.advance, [])
        self.assertIn('fix cap-9', self._storm(job.actions)[0]['body'])

    def test_prs_and_other_labels_are_not_capped(self):
        job, _ = _job(pipeline_proven=False)
        job.actions = [self._finding_issue(n) for n in range(3)]
        job.actions.append(dict(self._finding_issue(5), op='open_pr', files={}, branch='x'))
        job.actions.append(dict(self._finding_issue(6), labels=['re-review']))
        job.plan_alerts()
        self.assertEqual(self._storm(job.actions), [])
        self.assertEqual(len(job.actions), 5)

    def test_proven_uses_issues_per_day(self):
        """PIP-4: with `pipeline_proven` true the shared daily cap is `issues_per_day`."""
        job, _ = _job(pipeline_proven=True)
        job.actions = [self._finding_issue(n) for n in range(4)]
        job.plan_alerts()
        self.assertEqual(len(_opened(job.actions)), 4, 'a 4th issue opens once the pipeline is proven')
        self.assertEqual(self._storm(job.actions), [])

        job2, _ = _job(pipeline_proven=True)
        job2.actions = [self._finding_issue(n) for n in range(4)]
        job2.alerts = [{'kind': 'dwell', 'subject': 're-review:s%d' % n, 'evidence': 'e'} for n in range(2)]
        job2.plan_alerts()
        regular = [a for a in _opened(job2.actions) if not a['title'].startswith('freshness-alert: storm')]
        self.assertEqual(len(regular), amod.ISSUES_PER_DAY)
        self.assertEqual(len(self._storm(job2.actions)), 1)

    def _upstream(self):
        finding = {'kind': 'upstream-change', 'skill': 'anthropic-models-deprecations',
                   'subject': 'anthropic-models-deprecations:abc', 'file': None, 'line': None,
                   'evidence': 'diff', 'fix': None}
        return finding, fmod.finding_fingerprint(finding)

    def test_folded_upstream_change_is_parked_for_the_classifier(self):
        """Issue #307: an edge-triggered upstream finding past the cap goes back to `upstream_pending`."""
        finding, fp = self._upstream()
        job, _ = _job(pipeline_proven=False)
        job.upstream_routed = {fp: finding}
        job.actions = [self._finding_issue(n) for n in range(3)]
        job.actions.append(dict(self._finding_issue(9, 'upstream-change'), fingerprint=fp))
        job.plan_alerts()
        self.assertEqual(job.state['upstream_pending'][fp], finding)
        self.assertIn('fix cap-9', self._storm(job.actions)[0]['body'])

    def test_folded_upstream_finding_with_a_freshness_label_is_parked(self):
        """An upstream finding routed as a `freshness` item (a schema PR turned issue) is parked too."""
        finding, fp = self._upstream()
        job, _ = _job(pipeline_proven=False)
        job.upstream_routed = {fp: finding}
        job.actions = [self._finding_issue(n) for n in range(3)]
        job.actions.append(dict(self._finding_issue(9), fingerprint=fp))
        job.plan_alerts()
        self.assertEqual(job.state['upstream_pending'][fp], finding)

    def test_kept_upstream_change_is_not_parked(self):
        finding, fp = self._upstream()
        job, _ = _job(pipeline_proven=False)
        job.upstream_routed = {fp: finding}
        job.actions = [dict(self._finding_issue(9, 'upstream-change'), fingerprint=fp)]
        job.actions += [self._finding_issue(n) for n in range(3)]
        job.plan_alerts()
        self.assertNotIn(fp, job.state['upstream_pending'])

    def test_folded_freshness_issue_is_not_parked(self):
        job, _ = _job(pipeline_proven=False)
        job.upstream_routed = {}
        job.actions = [self._finding_issue(n) for n in range(4)]
        job.plan_alerts()
        self.assertEqual(job.state.get('upstream_pending', {}), {})


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)

    def _load(self, **changes):
        config = runmod.load_config()
        config.update(changes)
        path = os.path.join(self.tmp, 'config.json')
        with open(path, 'w', encoding='utf-8') as handle:
            json.dump(config, handle)
        return runmod.load_config(path)

    def test_tracked_milestone_and_proof_flag(self):
        config = runmod.load_config()
        self.assertEqual(config['milestone'], 'M6')
        # PIP-4 passed: canary #284 closed by iwb PR #286 through iwb's own gate.
        self.assertIs(config['pipeline_proven'], True)

    def test_milestone_enables_both_late_rows(self):
        milestone = runmod.load_config()['milestone']
        for state in ('consumer-bump-pr', 'freshness-issue-unpicked'):
            self.assertTrue(dwell.enabled(dwell.limit(state), milestone), state)
            self.assertFalse(dwell.enabled(dwell.limit(state), 'M4'), state)

    def test_unknown_milestone_still_fails(self):
        with self.assertRaises(runmod.RunError):
            self._load(milestone='M9')

    def test_pipeline_proven_must_be_a_bool(self):
        self.assertIs(self._load(pipeline_proven=True)['pipeline_proven'], True)
        with self.assertRaises(runmod.RunError):
            self._load(pipeline_proven='yes')

    def test_missing_pipeline_proven_means_unproven(self):
        config = runmod.load_config()
        del config['pipeline_proven']
        job, _ = _job()
        job.config = config
        self.assertEqual(job.issue_cap(), runmod.UNPROVEN_ISSUES_PER_DAY)


class LabelEventsTests(unittest.TestCase):
    def test_reads_only_label_events(self):
        fake = EventsGitHub(events={5: [{'event': 'closed', 'created_at': _iso(NOW)},
                                        _label_event('bot:planned', _iso(NOW))]})
        gh = _deps(fake, 'actions').github
        self.assertEqual(gh.label_events(5),
                         [{'event': 'labeled', 'label': 'bot:planned', 'created_at': _iso(NOW)}])
        self.assertEqual([m for m, _p, _b in fake.requests], ['GET'])


if __name__ == '__main__':
    unittest.main()
