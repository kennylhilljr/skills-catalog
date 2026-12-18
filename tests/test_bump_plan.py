"""Tests for tools/bump_plan.py, the bump PR title and body (BMP-2, INV-8).

Fixtures in tests/fixtures/bump/: `old/` is the consumer's pinned catalog
commit and `new/` the tag. Between them `alpha` changes (1.0.0 to 1.1.0),
`beta` is unchanged but marked stale, `gamma` is removed, `delta` is added,
held `sdd-held` changes, held `sdd-quiet` does not, and `zz-canary` changes.
"""

import contextlib
import copy
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURES = os.path.join(REPO, 'tests', 'fixtures', 'bump')
TAG = 'v2026.12.17.1'
# Built at runtime so this file holds no absolute path (AGENTS.md).
SLASH = chr(47)
OPT = SLASH + 'opt' + SLASH + 'x'
SECTIONS = ('Changed skills', 'Added', 'Removed', 'Stale', 'Freshness of ' + TAG, 'Held, not delivered')


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(REPO, rel))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bump_plan = _load('catalog_bump_plan_under_test', os.path.join('tools', 'bump_plan.py'))
scrub = _load('catalog_scrub_for_bump_plan', os.path.join('tools', 'scrub.py'))


def _read(*parts):
    with open(os.path.join(FIXTURES, *parts), encoding='utf-8') as handle:
        return handle.read()


def _catalog(side):
    return json.loads(_read(side, 'catalog.json'))


def _changelogs(side):
    return {'alpha': _read(side, 'skills', 'alpha', 'SKILL.md')}


def _section(body, heading):
    """The lines under `## heading`, up to the next heading, blank lines dropped."""
    lines = body.splitlines()
    start = lines.index('## ' + heading) + 1
    out = []
    for line in lines[start:]:
        if line.startswith('## '):
            break
        if line.strip():
            out.append(line)
    return out


def _beat(result, end, last_success=None):
    return {'run_id': '1', 'start': end, 'end': end, 'result': result, 'counts': {},
            'last_success': last_success if last_success is not None else (end if result == 'ok' else None)}


def _plan(freshness=None, old=None, new=None, **kw):
    return bump_plan.plan(old if old is not None else _catalog('old'),
                          new if new is not None else _catalog('new'),
                          _changelogs('old'), _changelogs('new'), freshness, TAG, **kw)


class BumpPlanTest(unittest.TestCase):

    def test_changed_skill_lists_versions_and_only_new_changelog_rows(self):
        result = _plan()
        self.assertEqual([item['name'] for item in result['changed']], ['alpha'])
        item = result['changed'][0]
        self.assertEqual((item['old_version'], item['new_version']), ('1.0.0', '1.1.0'))
        self.assertEqual(item['changelog'], ['1.0.1: Fixed a typo', '1.1.0: Added a step for `a \\| b` pipes'])
        rows = _section(result['body'], 'Changed skills')
        self.assertEqual(rows[0], '| Skill | Old | New | Changelog |')
        self.assertEqual(rows[2], '| alpha | 1.0.0 | 1.1.0 | 1.0.1: Fixed a typo<br>1.1.0: Added a step for `a \\| b` pipes |')
        self.assertNotIn('First version', result['body'])

    def test_added_and_removed_delivered_skills(self):
        result = _plan()
        self.assertEqual(result['added'], ['delta'])
        self.assertEqual(result['removed'], ['gamma'])
        self.assertEqual(_section(result['body'], 'Added'), ['- delta'])
        self.assertEqual(_section(result['body'], 'Removed'), ['- gamma'])

    def test_held_change_never_in_delivered_sections(self):
        result = _plan()
        delivered = [item['name'] for item in result['changed']] + result['added'] + result['removed'] + result['stale']
        self.assertNotIn('sdd-held', delivered)
        self.assertEqual(result['held_changed'], [{'name': 'sdd-held', 'old_version': '1.0.0', 'new_version': '1.0.1'}])
        self.assertEqual(_section(result['body'], 'Held, not delivered'), ['- sdd-held: 1.0.0 to 1.0.1'])
        for heading in SECTIONS[:4]:
            self.assertNotIn('sdd-', '\n'.join(_section(result['body'], heading)))
        self.assertNotIn('sdd-quiet', result['body'])

    def test_skill_moved_to_held_is_not_delivered(self):
        new = _catalog('new')
        moved = new['skills'].pop(1)  # beta
        moved = dict(moved, path='.held/beta', consumers='none', files={'SKILL.md': '0' * 64})
        new['held'].append(moved)
        result = _plan(new=new)
        self.assertNotIn('beta', result['removed'] + result['stale'] + [i['name'] for i in result['changed']])
        self.assertIn({'name': 'beta', 'old_version': '1.0.0', 'new_version': '1.0.0'}, result['held_changed'])

    def test_skill_promoted_from_held_is_added(self):
        old, new = _catalog('old'), _catalog('new')
        promoted = new['held'].pop(0)  # sdd-held
        new['skills'].append(dict(promoted, path='skills/sdd-held', consumers='all'))
        result = _plan(old=old, new=new)
        self.assertIn('sdd-held', result['added'])
        self.assertEqual(result['held_changed'], [])
        self.assertEqual(_section(result['body'], 'Held, not delivered'), ['none'])

    def test_unsafe_free_text_is_withheld(self):
        home = '/' + 'Users' + '/someone/'
        old, new = _changelogs('old'), _changelogs('new')
        new['alpha'] = new['alpha'].replace('Fixed a typo', 'Moved from ' + home + 'x').replace(
            'Added a step', 'Merged secretskill into it, a step')
        freshness = {'actions': None, 'mac': None, 'open': [
            {'skill': 'beta', 'kind': 'age', 'url': 'file://' + home + 'state.json'},
            {'skill': 'delta', 'kind': 'path ' + OPT, 'url': 'https://github.com/x/y/issues/2'},
        ]}
        result = bump_plan.plan(_catalog('old'), _catalog('new'), old, new, freshness, TAG, excluded=('secretskill',))
        self.assertEqual(result['changed'][0]['changelog'], [bump_plan.WITHHELD, bump_plan.WITHHELD])
        self.assertNotIn('secretskill', result['body'])
        self.assertNotIn(home, result['body'])
        self.assertNotIn(OPT, result['body'])
        self.assertIn('- beta: age ' + bump_plan.WITHHELD, result['body'])
        self.assertIn('- delta: ' + bump_plan.WITHHELD, result['body'])
        self.assertEqual(scrub.scan_text(result['body'], 'bump-body.md'), [])

    def test_absolute_path_forms_are_withheld(self):
        back = chr(92)
        for text in ('in ' + SLASH + 'tmp', 'C:' + back + 'secret', 'D:' + SLASH + 'x', back * 2 + 'host' + back + 'share',
                     'file:' + SLASH * 3 + 'tmp', 'path:' + SLASH + 'tmp'):
            self.assertEqual(bump_plan._safe(text, []), bump_plan.WITHHELD, repr(text))
        for text in ('skills' + SLASH + 'x', 'and' + SLASH + 'or', 'https:' + SLASH * 2 + 'github.com' + SLASH + 'a', 'a ' + back + '| b'):
            self.assertEqual(bump_plan._safe(text, []), text, repr(text))

    def test_excluded_names_match_in_any_case(self):
        new = _changelogs('new')
        new['alpha'] = new['alpha'].replace('Fixed a typo', 'Merged SecretSkill')
        cat = _catalog('new')
        cat['skills'].append(dict(cat['skills'][2], name='SECRETSKILL-two', path='skills/SECRETSKILL-two'))
        result = bump_plan.plan(_catalog('old'), cat, _changelogs('old'), new, None, TAG, excluded=('secretskill',))
        self.assertNotIn('secretskill', result['body'].lower())
        self.assertEqual(result['changed'][0]['changelog'][0], bump_plan.WITHHELD)

    def test_unparseable_changelog_version_is_skipped(self):
        new = _changelogs('new')
        new['alpha'] = new['alpha'].replace('| 1.0.1 |', '| next |')
        result = bump_plan.plan(_catalog('old'), _catalog('new'), _changelogs('old'), new, None, TAG)
        self.assertEqual([line.split(':')[0] for line in result['changed'][0]['changelog']], ['1.1.0'])

    def test_impossible_heartbeat_time_is_unknown(self):
        for when in ('2026-99-99T99:99:99+99:99', '2026-12-17T08:00:00+00:00' + chr(10), '2026-12-17T08:00:00+00:60'):
            lines = _section(_plan({'actions': _beat('ok', when), 'mac': None, 'open': []})['body'], 'Freshness of ' + TAG)
            self.assertEqual(lines[0], '- actions: unknown', repr(when))

    def test_cli_skips_changelog_outside_catalog_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            inner = os.path.join(tmp, 'inner')
            os.makedirs(os.path.join(tmp, 'outside'))
            os.makedirs(inner)
            with open(os.path.join(tmp, 'outside', 'SKILL.md'), 'w', encoding='utf-8') as handle:
                handle.write(_read('new', 'skills', 'alpha', 'SKILL.md'))
            cat = _catalog('new')
            cat['skills'][0]['path'] = '..' + SLASH + 'outside'
            for side, data in (('old', _catalog('old')), ('new', cat)):
                with open(os.path.join(inner, side + '.json'), 'w', encoding='utf-8') as handle:
                    json.dump(data, handle)
            texts = bump_plan._read_changelogs(cat, inner, [])
            self.assertNotIn('alpha', texts)
            cat['skills'][0]['path'] = 'skills' + chr(0) + 'alpha'
            self.assertNotIn('alpha', bump_plan._read_changelogs(cat, inner, []))

    def test_heartbeat_with_unsafe_time_is_unknown(self):
        home = SLASH + 'Users' + SLASH + 'someone' + SLASH
        freshness = {'actions': _beat('ok', home + 'x'),
                     'mac': _beat('failed', '2026-12-17T08:00:00+00:00', home + 'y'), 'open': []}
        lines = _section(_plan(freshness)['body'], 'Freshness of ' + TAG)
        self.assertEqual(lines[:2], ['- actions: unknown', '- mac: failed at 2026-12-17T08:00:00+00:00, last success unknown'])

    def test_home_relative_changelog_path_is_kept(self):
        new = _changelogs('new')
        new['alpha'] = new['alpha'].replace('Fixed a typo', 'Imported from `~/.claude/skills/alpha`')
        result = bump_plan.plan(_catalog('old'), _catalog('new'), _changelogs('old'), new, None, TAG)
        self.assertEqual(result['changed'][0]['changelog'][0], '1.0.1: Imported from `~/.claude/skills/alpha`')

    def test_canary_never_named(self):
        for result in (_plan(), _plan(new=dict(_catalog('new'), held=_catalog('new')['held'] + [
                {'name': 'zz-canary', 'path': '.held/zz-canary', 'version': '9.9.9', 'files': {'SKILL.md': '1' * 64}}]))):
            self.assertNotIn('zz-canary', result['body'])
            self.assertNotIn('zz-canary', json.dumps({k: v for k, v in result.items() if k != 'body'}))

    def test_excluded_names_never_named(self):
        freshness = {'actions': None, 'mac': None, 'open': [{'skill': 'delta', 'kind': 'link', 'url': 'https://github.com/x/y/issues/1'}]}
        result = _plan(freshness, excluded=('delta', 'alpha'))
        self.assertNotIn('delta', result['body'])
        self.assertNotIn('alpha', result['body'])
        self.assertEqual(result['added'], [])
        self.assertEqual(result['changed'], [])

    def test_stale_listed_even_when_unchanged(self):
        result = _plan()
        self.assertEqual(result['stale'], ['beta'])
        self.assertNotIn('beta', [item['name'] for item in result['changed']])
        self.assertEqual(_section(result['body'], 'Stale'), ['- beta'])

    def test_missing_heartbeat_is_unknown(self):
        result = _plan(None)
        self.assertEqual(_section(result['body'], 'Freshness of ' + TAG)[:2], ['- actions: unknown', '- mac: unknown'])
        self.assertNotIn(': ok', result['body'])
        result = _plan({'actions': {}, 'mac': {'result': 'ok'}, 'open': []})
        self.assertEqual(_section(result['body'], 'Freshness of ' + TAG)[:2], ['- actions: unknown', '- mac: unknown'])

    def test_ok_heartbeat_shows_its_time_and_failed_shows_last_success(self):
        freshness = {'actions': _beat('ok', '2026-12-17T11:02:03+00:00'),
                     'mac': _beat('failed', '2026-12-17T08:00:00+00:00', '2026-12-15T08:00:00+00:00'),
                     'open': []}
        lines = _section(_plan(freshness)['body'], 'Freshness of ' + TAG)
        self.assertEqual(lines[0], '- actions: ok at 2026-12-17T11:02:03+00:00')
        self.assertEqual(lines[1], '- mac: failed at 2026-12-17T08:00:00+00:00, last success 2026-12-15T08:00:00+00:00')

    def test_open_findings_only_for_delivered_skills(self):
        url = 'https://github.com/kennylhilljr/skills-catalog/issues/'
        freshness = {'actions': None, 'mac': None, 'open': [
            {'skill': 'sdd-held', 'kind': 'link', 'url': url + '1'},
            {'skill': 'zz-canary', 'kind': 'age', 'url': url + '2'},
            {'skill': 'beta', 'kind': 'age', 'url': url + '3'},
            {'skill': 'gamma', 'kind': 'link', 'url': url + '4'},
        ]}
        lines = _section(_plan(freshness)['body'], 'Freshness of ' + TAG)
        self.assertEqual(lines[2:], ['Open findings:', '- beta: age ' + url + '3'])

    def test_title_is_exact(self):
        self.assertEqual(_plan()['title'], 'skills: bump shared to v2026.12.17.1')

    def test_identical_catalogs_give_none_everywhere(self):
        cat = _catalog('new')
        for entry in cat['skills']:
            entry.pop('stale', None)
        result = bump_plan.plan(cat, copy.deepcopy(cat), {}, {}, None, TAG)
        for key in ('changed', 'added', 'removed', 'stale', 'held_changed'):
            self.assertEqual(result[key], [], key)
        for heading in SECTIONS:
            self.assertIn('none', _section(result['body'], heading), heading)
        for heading in ('Changed skills', 'Added', 'Removed', 'Stale', 'Held, not delivered'):
            self.assertEqual(_section(result['body'], heading), ['none'], heading)

    def test_changed_without_changelog_text_says_none(self):
        result = bump_plan.plan(_catalog('old'), _catalog('new'), {}, {}, None, TAG)
        self.assertEqual(result['changed'][0]['changelog'], [])
        self.assertIn('| alpha | 1.0.0 | 1.1.0 | none |', result['body'])

    def test_body_passes_scrub_rules(self):
        freshness = {'actions': _beat('ok', '2026-12-17T11:02:03+00:00'), 'mac': None,
                     'open': [{'skill': 'beta', 'kind': 'age', 'url': 'https://github.com/kennylhilljr/skills-catalog/issues/9'}]}
        body = _plan(freshness)['body']
        self.assertEqual(scrub.scan_text(body, 'bump-body.md'), [])
        self.assertNotRegex(body, r'(^|[\s(])/(Users|home|tmp|private|var)/')
        self.assertNotIn(chr(64), body)
        self.assertNotIn(chr(0x2013), body)
        self.assertNotIn(chr(0x2014), body)

    def test_import_has_no_side_effects(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            _load('catalog_bump_plan_import_check', os.path.join('tools', 'bump_plan.py'))
        self.assertEqual((out.getvalue(), err.getvalue()), ('', ''))

    def test_cli_plan_prints_body(self):
        proc = subprocess.run(
            [sys.executable, '-B', os.path.join(REPO, 'tools', 'bump_plan.py'), '--plan',
             os.path.join(FIXTURES, 'old', 'catalog.json'), os.path.join(FIXTURES, 'new', 'catalog.json'),
             '--tag', TAG],
            capture_output=True, text=True, check=False,
            env=dict(os.environ, SKILLS_CATALOG_EXCLUDE_FILE=os.path.join(FIXTURES, 'no-such-list.txt')))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, _plan(None)['body'])

    def test_cli_reads_exclusion_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            listing = os.path.join(tmp, 'exclude.txt')
            with open(listing, 'w', encoding='utf-8') as handle:
                handle.write('# comment' + chr(10) + 'Delta' + chr(10))
            cmd = [sys.executable, '-B', os.path.join(REPO, 'tools', 'bump_plan.py'), '--plan',
                   os.path.join(FIXTURES, 'old', 'catalog.json'), os.path.join(FIXTURES, 'new', 'catalog.json')]
            env = dict(os.environ, SKILLS_CATALOG_EXCLUDE_FILE=listing)
            for args, environ in ((['--exclude', listing], None), ([], env)):
                proc = subprocess.run(cmd + args, capture_output=True, text=True, check=False, env=environ)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertNotIn('delta', proc.stdout)
                self.assertIn('- gamma', proc.stdout)
            proc = subprocess.run(cmd + ['--exclude', os.path.join(tmp, 'missing.txt')],
                                  capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 2)
            self.assertNotIn(tmp, proc.stderr)

    def test_cli_unreadable_catalog_exits_2_without_path(self):
        missing = os.path.join(FIXTURES, 'nope.json')
        proc = subprocess.run(
            [sys.executable, '-B', os.path.join(REPO, 'tools', 'bump_plan.py'), '--plan', missing, missing],
            capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn(FIXTURES, proc.stderr)


if __name__ == '__main__':
    unittest.main()
