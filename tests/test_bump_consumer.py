"""Tests for tools/bump_consumer.py (BMP-1, INV-8).

Each test builds a fake catalog as a local bare repository with several tags,
and a consumer that holds it as a submodule at `.agents/skills/shared`,
pinned to the oldest tag with its links committed. The fake catalog URL is
the bare repository's path, passed through the `catalog_url` seam, and the
tests relax the file protocol through the test-only `_protocol_flags` seam;
one test proves the production flags refuse that local fetch.
"""

import importlib.util
import inspect
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LINK_TOOL = os.path.join(REPO, 'tools', 'link-consumer')
SHARED = '.agents/skills/shared'
PREFIX = '../../.agents/skills/shared/skills/'
TEST_FLAGS = ('-c', 'protocol.file.allow=always',
              '-c', 'protocol.ext.allow=never')

_spec = importlib.util.spec_from_file_location(
    'bump_consumer', os.path.join(REPO, 'tools', 'bump_consumer.py'))
bump = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bump)

T1 = 'v2026.12.01.1'
T_CONTENT = 'v2026.12.02.1'
T_ADD = 'v2026.12.03.1'
T_REMOVE = 'v2026.12.04.1'
T_HELD = 'v2026.12.05.1'
T_BAD_HELD = 'v2026.12.06.1'
T_BAD_CANARY = 'v2026.12.07.1'

# A link-consumer that wrongly links one extra name; the guard must catch it.
BAD_TOOL = '''#!/usr/bin/env python3
import argparse, os
p = argparse.ArgumentParser()
p.add_argument('--root', default='.')
p.add_argument('--check', action='store_true')
a = p.parse_args()
if not a.check:
    d = os.path.join(a.root, '.claude', 'skills')
    os.makedirs(d, exist_ok=True)
    for name in ('a', 'b'):
        if not os.path.lexists(os.path.join(d, name)):
            os.symlink('../../.agents/skills/shared/skills/' + name,
                       os.path.join(d, name))
    os.symlink('../../.agents/skills/shared/%s', os.path.join(d, '%s'))
'''


def env():
    clean = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    clean.update({'GIT_CONFIG_NOSYSTEM': '1', 'GIT_TERMINAL_PROMPT': '0'})
    return clean


GIT = ['git', '-c', 'user.name=t', '-c', 'user.email=test',
       '-c', 'commit.gpgsign=false', '-c', 'tag.gpgsign=false',
       '-c', 'init.defaultBranch=main', '-c', 'protocol.file.allow=always',
       '-c', 'core.hooksPath=/dev/null']


def git(cwd, *args):
    result = subprocess.run(GIT + ['-C', cwd] + list(args),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            universal_newlines=True, env=env())
    if result.returncode != 0:
        raise AssertionError('git %s: %s' % (args, result.stderr))
    return result.stdout


def entry(name, path):
    return {'name': name, 'path': path, 'version': '1.0.0',
            'consumers': 'all', 'files': {}}


class BumpConsumerTestCase(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='bump consumer ')
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.work = os.path.join(self.tmp, 'catalog-work')
        self.bare = os.path.join(self.tmp, 'catalog.git')
        os.makedirs(self.work)
        git(self.work, 'init', '-q')
        self.tag_catalog(T1, ['a', 'b'], ['sdd-x'])
        self.tag_catalog(T_CONTENT, ['a', 'b'], ['sdd-x'], body='v2',
                         annotated=True)
        self.tag_catalog(T_ADD, ['a', 'b', 'c'], ['sdd-x'])
        self.tag_catalog(T_REMOVE, ['a'], ['sdd-x'])
        self.tag_catalog(T_HELD, ['a', 'b'], ['sdd-x', 'sdd-y', 'zz-canary'],
                         extra_skills=[entry('sdd-y', '.held/sdd-y'),
                                       entry('zz-canary', 'skills/zz-canary')])
        self.tag_catalog(T_BAD_HELD, ['a', 'b'], ['sdd-x'],
                         tool=BAD_TOOL % ('.held/sdd-x', 'sdd-x'))
        self.tag_catalog(T_BAD_CANARY, ['a', 'b', 'zz-canary'], ['sdd-x'],
                         tool=BAD_TOOL % ('skills/zz-canary', 'zz-canary'),
                         extra_skills=[entry('zz-canary', 'skills/zz-canary')],
                         skill_names=['a', 'b'])
        git(self.tmp, 'clone', '-q', '--bare', self.work, self.bare)
        self.consumer = os.path.join(self.tmp, 'consumer')
        os.makedirs(self.consumer)
        git(self.consumer, 'init', '-q')
        with open(os.path.join(self.consumer, 'README.md'), 'w') as handle:
            handle.write('consumer\n')
        git(self.consumer, 'add', 'README.md')
        git(self.consumer, 'commit', '-q', '-m', 'init')
        git(self.consumer, 'submodule', 'add', '-q', self.bare, SHARED)
        self.sub = os.path.join(self.consumer, SHARED)
        git(self.sub, 'checkout', '-q', '--detach', T1)
        subprocess.run([sys.executable, '-B', LINK_TOOL, '--root',
                        self.consumer], check=True, stdout=subprocess.PIPE)
        git(self.consumer, 'add', '-A')
        git(self.consumer, 'commit', '-q', '-m', 'pin shared at ' + T1)
        self.old = git(self.sub, 'rev-parse', 'HEAD').strip()

    def tag_catalog(self, tag, skills, held, body='v1', annotated=False,
                    extra_skills=(), tool=None, skill_names=None):
        for folder in ('skills', '.held', 'tools'):
            shutil.rmtree(os.path.join(self.work, folder), True)
        tools = os.path.join(self.work, 'tools')
        os.makedirs(tools)
        target = os.path.join(tools, 'link-consumer')
        if tool is None:
            shutil.copy(LINK_TOOL, target)
        else:
            with open(target, 'w') as handle:
                handle.write(tool)
        for kind, names in (('skills', skills), ('.held', held)):
            for name in names:
                folder = os.path.join(self.work, kind, name)
                os.makedirs(folder)
                with open(os.path.join(folder, 'SKILL.md'), 'w') as handle:
                    handle.write('---\nname: %s\n---\n%s\n' % (name, body))
        listed = skills if skill_names is None else skill_names
        data = {'version': 1,
                'skills': [entry(n, 'skills/' + n) for n in listed]
                + list(extra_skills),
                'held': [entry(n, '.held/' + n) for n in held]}
        with open(os.path.join(self.work, 'catalog.json'), 'w') as handle:
            json.dump(data, handle)
        git(self.work, 'add', '-A')
        git(self.work, 'commit', '-q', '-m', 'catalog ' + tag)
        if annotated:
            git(self.work, 'tag', '-a', '-m', tag, tag)
        else:
            git(self.work, 'tag', tag)

    def commit_of(self, tag):
        return git(self.bare, 'rev-parse', tag + '^{commit}').strip()

    def update(self, tag, **kwargs):
        kwargs.setdefault('catalog_url', self.bare)
        kwargs.setdefault('_protocol_flags', TEST_FLAGS)
        return bump.update(self.consumer, tag, **kwargs)

    def state(self):
        """Index, working tree status, links and submodule HEAD."""
        links = os.path.join(self.consumer, '.claude', 'skills')
        return {
            'index': git(self.consumer, 'ls-files', '-s'),
            'status': git(self.consumer, 'status', '--porcelain',
                          '--untracked-files=all'),
            'links': {n: (os.readlink(os.path.join(links, n))
                          if os.path.islink(os.path.join(links, n))
                          else 'real')
                      for n in sorted(os.listdir(links))},
            'sub': git(self.sub, 'rev-parse', 'HEAD').strip(),
        }

    def assert_refused(self, tag, message, **kwargs):
        before = self.state()
        with self.assertRaises(bump.BumpError) as caught:
            self.update(tag, **kwargs)
        self.assertEqual(str(caught.exception), message)
        self.assertEqual(self.state(), before)


class UpdateTests(BumpConsumerTestCase):

    def test_newer_tag_stages_exactly_the_gitlink(self):
        result = self.update(T_CONTENT)
        new = self.commit_of(T_CONTENT)
        self.assertEqual(result, {'old_commit': self.old, 'new_commit': new,
                                  'paths': [SHARED]})
        staged = git(self.consumer, 'diff', '--cached', '--name-only')
        self.assertEqual(staged.split(), [SHARED])
        stage = git(self.consumer, 'ls-files', '-s', '--', SHARED).split()
        self.assertEqual(stage[:2], ['160000', new])
        self.assertEqual(git(self.consumer, 'status', '--porcelain'),
                         'M  ' + SHARED + '\n')
        # No commit was made.
        self.assertEqual(git(self.consumer, 'rev-list', '--count', 'HEAD'),
                         '2\n')

    def test_added_skill_adds_exactly_one_link(self):
        result = self.update(T_ADD)
        self.assertEqual(result['paths'], [SHARED, '.claude/skills/c'])
        self.assertEqual(
            os.readlink(os.path.join(self.consumer, '.claude/skills/c')),
            PREFIX + 'c')
        self.assertEqual(
            git(self.consumer, 'diff', '--cached', '--name-status').split(),
            ['M', SHARED, 'A', '.claude/skills/c'])

    def test_removed_skill_removes_exactly_one_link(self):
        result = self.update(T_REMOVE)
        self.assertEqual(result['paths'], [SHARED, '.claude/skills/b'])
        self.assertEqual(
            git(self.consumer, 'diff', '--cached', '--name-status').split(),
            ['M', SHARED, 'D', '.claude/skills/b'])

    def test_held_and_canary_never_get_a_link(self):
        # INV-8: held array, a skills entry under .held/ and zz-canary.
        result = self.update(T_HELD)
        self.assertEqual(result['paths'], [SHARED])
        self.assertEqual(
            sorted(os.listdir(os.path.join(self.consumer, '.claude/skills'))),
            ['a', 'b'])

    def test_link_to_held_from_tag_tool_is_too_wide(self):
        # INV-8: even when the tag's own tool links .held/, nothing is staged.
        self.assert_refused(T_BAD_HELD,
                            'bump change set too wide: .claude/skills/sdd-x')

    def test_canary_link_from_tag_tool_is_too_wide(self):
        self.assert_refused(T_BAD_CANARY,
                            'bump change set too wide: .claude/skills/zz-canary')

    def test_other_submodule_url_is_not_allowed(self):
        git(self.consumer, 'config', '-f', '.gitmodules',
            'submodule.%s.url' % SHARED, 'https://github.com/someone/fork.git')
        git(self.consumer, 'commit', '-q', '-am', 'repoint')
        self.assert_refused(T_CONTENT, 'submodule URL not allowed')

    def test_production_url_is_the_only_default(self):
        # The fixture's .gitmodules has the bare path, so the default URL
        # refuses it before any fetch.
        before = self.state()
        with self.assertRaises(bump.BumpError) as caught:
            bump.update(self.consumer, T_CONTENT)
        self.assertEqual(str(caught.exception), 'submodule URL not allowed')
        self.assertEqual(self.state(), before)

    def test_uninitialized_submodule_is_missing(self):
        git(self.consumer, 'submodule', 'deinit', '-q', '--force', SHARED)
        before = git(self.consumer, 'status', '--porcelain')
        with self.assertRaises(bump.BumpError) as caught:
            self.update(T_CONTENT)
        self.assertEqual(str(caught.exception), 'shared skills missing')
        self.assertEqual(git(self.consumer, 'status', '--porcelain'), before)

    def test_submodule_at_wrong_commit_is_missing(self):
        git(self.sub, 'checkout', '-q', '--detach', T_ADD)
        with self.assertRaises(bump.BumpError) as caught:
            self.update(T_CONTENT)
        self.assertEqual(str(caught.exception), 'shared skills missing')

    def test_unrelated_dirty_file_is_too_wide_and_tree_is_reset(self):
        with open(os.path.join(self.consumer, 'notes.txt'), 'w') as handle:
            handle.write('stray\n')
        self.assert_refused(T_ADD, 'bump change set too wide: notes.txt')
        with open(os.path.join(self.consumer, 'README.md'), 'a') as handle:
            handle.write('edit\n')
        self.assert_refused(T_ADD, 'bump change set too wide: README.md')

    def test_stray_file_written_during_bump_is_too_wide_and_reset(self):
        # A file that appears after the pre-check (here: written by the
        # tag's tool) is caught by the change-set guard and rolled back.
        real = bump.run_link_consumer

        def run_and_litter(root, *args):
            real(root, *args)
            if not args:
                with open(os.path.join(root, 'stray.txt'), 'w') as handle:
                    handle.write('x\n')
        before = self.state()
        with unittest.mock.patch.object(bump, 'run_link_consumer',
                                        run_and_litter):
            with self.assertRaises(bump.BumpError) as caught:
                self.update(T_ADD)
        self.assertEqual(str(caught.exception),
                         'bump change set too wide: stray.txt')
        self.assertFalse(os.path.lexists(
            os.path.join(self.consumer, 'stray.txt')))
        self.assertEqual(self.state(), before)

    def run_with_side_effect(self, tag, effect):
        real = bump.run_link_consumer

        def run(root, *args):
            real(root, *args)
            if not args:
                effect(root)
        with unittest.mock.patch.object(bump, 'run_link_consumer', run):
            with self.assertRaises(bump.BumpError) as caught:
                self.update(tag)
        return str(caught.exception)

    def test_edit_to_tracked_file_is_too_wide_and_restored(self):
        def edit(root):
            with open(os.path.join(root, 'README.md'), 'a') as handle:
                handle.write('changed\n')
        before = self.state()
        self.assertEqual(self.run_with_side_effect(T_ADD, edit),
                         'bump change set too wide: README.md')
        self.assertEqual(self.state(), before)
        with open(os.path.join(self.consumer, 'README.md')) as handle:
            self.assertEqual(handle.read(), 'consumer\n')

    def test_removing_a_project_link_is_too_wide(self):
        # A project's own link under .claude/skills is not a shared link,
        # so a bump may never remove it, even for a name the tag lacks.
        os.makedirs(os.path.join(self.consumer, 'docs', 'own'))
        with open(os.path.join(self.consumer, 'docs', 'own', 'SKILL.md'),
                  'w') as handle:
            handle.write('own\n')
        os.symlink('../../docs/own',
                   os.path.join(self.consumer, '.claude/skills/own'))
        git(self.consumer, 'add', '-A')
        git(self.consumer, 'commit', '-q', '-m', 'own link')
        before = self.state()
        self.assertEqual(
            self.run_with_side_effect(
                T_CONTENT,
                lambda root: os.unlink(os.path.join(root, '.claude/skills/own'))),
            'bump change set too wide: .claude/skills/own')
        self.assertEqual(self.state(), before)

    def test_commit_by_tag_tool_is_refused_and_undone(self):
        # A commit would hide a change from the staged diff; HEAD must
        # not move, and rollback moves it back.
        head = git(self.consumer, 'rev-parse', 'HEAD')

        def commit_held_link(root):
            with open(os.path.join(root, 'sneak.txt'), 'w') as handle:
                handle.write('x\n')
            git(root, 'add', 'sneak.txt')
            git(root, 'commit', '-q', '-m', 'sneak')
        before = self.state()
        self.assertEqual(self.run_with_side_effect(T_CONTENT, commit_held_link),
                         'bump change set too wide: consumer HEAD moved')
        self.assertEqual(git(self.consumer, 'rev-parse', 'HEAD'), head)
        self.assertEqual(self.state(), before)

    def test_orphan_branch_by_tag_tool_is_undone(self):
        head = git(self.consumer, 'rev-parse', 'HEAD')
        before = self.state()
        self.assertEqual(
            self.run_with_side_effect(
                T_CONTENT,
                lambda root: git(root, 'checkout', '-q', '--orphan', 'x')),
            'bump change set too wide: consumer HEAD moved')
        self.assertEqual(git(self.consumer, 'rev-parse', 'HEAD'), head)
        self.assertEqual(git(self.consumer, 'symbolic-ref', 'HEAD'),
                         'refs/heads/main\n')
        self.assertEqual(self.state(), before)

    def test_dirty_submodule_after_tool_is_too_wide(self):
        def litter_submodule(root):
            with open(os.path.join(root, SHARED, 'extra.txt'), 'w') as handle:
                handle.write('x\n')
        before = self.state()
        self.assertEqual(self.run_with_side_effect(T_CONTENT, litter_submodule),
                         'bump change set too wide: ' + SHARED)
        self.assertEqual(self.state(), before)
        self.assertFalse(os.path.exists(
            os.path.join(self.sub, 'extra.txt')))

    def test_removing_a_link_the_old_catalog_did_not_deliver_is_too_wide(self):
        # A link into .held/ is not a delivered link, so its removal is not
        # a bump change; the run stops for a human to look.
        os.symlink('../../.agents/skills/shared/.held/sdd-x',
                   os.path.join(self.consumer, '.claude/skills/sdd-x'))
        git(self.consumer, 'add', '-A')
        git(self.consumer, 'commit', '-q', '-m', 'stray held link')
        self.assert_refused(T_CONTENT,
                            'bump change set too wide: .claude/skills/sdd-x')

    def test_failed_rollback_is_reported(self):
        with unittest.mock.patch.object(bump.Rollback, '__call__',
                                        lambda self: False):
            with self.assertRaises(bump.BumpError) as caught:
                self.update(T_ADD, dry_run=True)
            self.assertEqual(str(caught.exception),
                             'dry run done' + bump.ROLLBACK_FAILED)
            git(self.consumer, 'reset', '-q', '--hard')
            git(self.consumer, 'clean', '-fdq')
            git(self.sub, 'checkout', '-q', '--detach', self.old)
            with self.assertRaises(bump.BumpError) as caught:
                self.update(T_BAD_HELD)
            self.assertEqual(
                str(caught.exception),
                'bump change set too wide: .claude/skills/sdd-x'
                + bump.ROLLBACK_FAILED)

    def test_real_folder_under_shared_name_is_too_wide(self):
        os.makedirs(os.path.join(self.consumer, '.claude/skills/c'))
        with open(os.path.join(self.consumer, '.claude/skills/c/SKILL.md'),
                  'w') as handle:
            handle.write('local\n')
        git(self.consumer, 'add', '-A')
        git(self.consumer, 'commit', '-q', '-m', 'local c')
        self.assert_refused(T_ADD, 'bump change set too wide: .claude/skills/c')

    def test_dry_run_leaves_consumer_unchanged(self):
        before = self.state()
        result = self.update(T_ADD, dry_run=True)
        self.assertEqual(result['paths'], [SHARED, '.claude/skills/c'])
        self.assertEqual(self.state(), before)
        self.assertEqual(git(self.sub, 'for-each-ref', 'refs/bump-consumer'),
                         '')

    def test_bad_tag_is_refused_before_any_git_call(self):
        with unittest.mock.patch.object(bump.subprocess, 'run') as run:
            with self.assertRaises(bump.BumpError):
                bump.update(self.consumer, 'main')
            with self.assertRaises(bump.BumpError):
                bump.update(self.consumer, 'v2026.12.01.1:refs/heads/x')
        run.assert_not_called()

    def test_production_flags_refuse_a_local_fetch(self):
        # Without the test seam the file transport is refused, and the
        # consumer is put back.
        self.assert_refused(T_CONTENT, 'cannot fetch tag ' + T_CONTENT,
                            _protocol_flags=bump.PROTOCOL_FLAGS)


class FetchArgvTests(unittest.TestCase):

    def test_production_fetch_argv_carries_protocol_flags_exactly(self):
        argv = bump.fetch_argv('consumer/.agents/skills/shared', T1, bump.CATALOG_URL)
        self.assertEqual(argv, [
            'git', '-c', 'core.hooksPath=/dev/null',
            '-c', 'submodule.recurse=false',
            '-c', 'protocol.file.allow=never', '-c', 'protocol.ext.allow=never',
            '-C', 'consumer/.agents/skills/shared', 'fetch', '--quiet',
            '--depth', '1', '--no-tags', '--no-recurse-submodules',
            '--no-write-fetch-head',
            'https://github.com/kennylhilljr/skills-catalog.git',
            '+refs/tags/v2026.12.01.1:refs/bump-consumer/tag'])

    def test_update_defaults_are_production(self):
        params = inspect.signature(bump.update).parameters
        self.assertEqual(params['catalog_url'].default,
                         'https://github.com/kennylhilljr/skills-catalog.git')
        self.assertEqual(params['_protocol_flags'].default,
                         ('-c', 'protocol.file.allow=never',
                          '-c', 'protocol.ext.allow=never'))


class CliTests(BumpConsumerTestCase):

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        real = bump.update

        def seam(consumer_dir, tag, dry_run=False):
            return real(consumer_dir, tag, catalog_url=self.bare,
                        dry_run=dry_run, _protocol_flags=TEST_FLAGS)
        with unittest.mock.patch.object(bump, 'update', seam), \
                unittest.mock.patch.object(sys, 'stdout', out), \
                unittest.mock.patch.object(sys, 'stderr', err):
            code = bump.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_cli_prints_one_line_per_staged_path(self):
        code, out, err = self.run_main(self.consumer, '--tag', T_ADD)
        self.assertEqual(code, 0, err)
        self.assertEqual(out, SHARED + '\n.claude/skills/c\n')

    def test_cli_dry_run_and_refusal(self):
        before = self.state()
        code, out, _ = self.run_main(self.consumer, '--tag', T_REMOVE,
                                     '--dry-run')
        self.assertEqual(code, 0)
        self.assertEqual(out, SHARED + '\n.claude/skills/b\n')
        self.assertEqual(self.state(), before)
        with open(os.path.join(self.consumer, 'x.txt'), 'w') as handle:
            handle.write('x\n')
        code, out, err = self.run_main(self.consumer, '--tag', T_ADD)
        self.assertEqual(code, 1)
        self.assertEqual(out, '')
        self.assertEqual(err, 'bump_consumer: bump change set too wide: x.txt\n')


if __name__ == '__main__':
    unittest.main()
