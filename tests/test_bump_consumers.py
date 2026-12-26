"""Tests for tools/bump-consumers (BMP-1, BMP-3, BMP-4, INV-5).

Each test builds a fake catalog as a local bare repository with three tags
and a `freshness-state` branch, and two consumers as local bare
repositories that hold it as a submodule at `.agents/skills/shared`, pinned
to the oldest tag. GitHub is a fake transport that records every call. The
fake URLs reach the runner through the `url_for` and `catalog_url` seams,
and the file protocol is relaxed through the test-only `protocol_flags`
seam; one test proves the production flags refuse that local clone.
"""

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(REPO, 'tools', 'bump-consumers')
LINK_TOOL = os.path.join(REPO, 'tools', 'link-consumer')
SHARED = '.agents/skills/shared'
TEST_FLAGS = ('-c', 'protocol.file.allow=always', '-c', 'protocol.ext.allow=never')

_loader = importlib.machinery.SourceFileLoader('bump_consumers', TOOL)
_spec = importlib.util.spec_from_loader('bump_consumers', _loader)
runner = importlib.util.module_from_spec(_spec)
_loader.exec_module(runner)

T1 = 'v2026.12.01.1'
T2 = 'v2026.12.02.1'
T3 = 'v2026.12.03.1'
A = 'owner/consumer-a'
B = 'owner/consumer-b'
TOKEN = 'tok-test-9f8e7d6c5b4a'
AUTHOR = ('bump-bot[bot]', 'bump-bot-noreply')
FORBIDDEN = re.compile(r'/merges?(/|$)|/reviews?(/|$)')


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


def skill_text(name, version, rows):
    table = '\n'.join('| %s | 2026-12-01 | %s |' % row for row in rows)
    return ('---\nname: %s\n---\nbody %s\n\n## Changelog\n\n| Version | Date | Change |\n'
            '| --- | --- | --- |\n%s\n' % (name, version, table))


class FakeGitHub:
    """Pulls, labels and a call log for any number of repositories."""

    def __init__(self, labels=()):
        self.calls = []
        self.pulls = {}
        self.labels = set(labels)
        self.next_number = 7
        self.fail_create = False

    def __call__(self, method, path, body):
        self.calls.append((method, path, body))
        match = re.match(r'^/repos/([^/]+/[^/]+)(/.*)$', path)
        repo, rel = match.group(1), match.group(2)
        bare = rel.split('?', 1)[0]
        if method == 'GET' and bare == '/pulls':
            return 200, [pr for pr in self.pulls.values() if pr['_repo'] == repo and pr['state'] == 'open']
        if method == 'POST' and bare == '/pulls' and self.fail_create:
            return 502, {'message': 'Bad Gateway'}
        if method == 'POST' and bare == '/pulls':
            number = self.next_number
            self.next_number += 1
            self.pulls[number] = {'_repo': repo, 'number': number, 'state': 'open',
                                  'title': body['title'], 'body': body['body'], 'labels': [],
                                  'base': {'ref': body['base']},
                                  'head': {'ref': body['head'], 'repo': {'full_name': repo}}}
            return 201, dict(self.pulls[number])
        if method == 'PATCH' and bare.startswith('/pulls/'):
            pr = self.pulls[int(bare.rsplit('/', 1)[1])]
            pr.update(body)
            return 200, dict(pr)
        if method == 'GET' and bare.startswith('/labels/'):
            name = bare[len('/labels/'):]
            return (200, {'name': name}) if (repo, name) in self.labels else (404, {'message': 'Not Found'})
        if method == 'POST' and re.match(r'^/issues/\d+/labels$', bare):
            self.pulls[int(bare.split('/')[2])]['labels'].extend(body['labels'])
            return 200, []
        return 404, {'message': 'Not Found'}

    def prs(self, repo):
        return [pr for pr in self.pulls.values() if pr['_repo'] == repo]


class BumpConsumersTestCase(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='bump consumers ')
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.work = os.path.join(self.tmp, 'catalog-work')
        self.catalog = os.path.join(self.tmp, 'catalog.git')
        os.makedirs(self.work)
        git(self.work, 'init', '-q')
        self.tag_catalog(T1, {'alpha': '1.0.0', 'beta': '1.0.0'})
        self.tag_catalog(T2, {'alpha': '1.1.0', 'beta': '1.0.0'})
        self.tag_catalog(T3, {'alpha': '1.2.0', 'beta': '1.0.0', 'gamma': '1.0.0'})
        git(self.work, 'checkout', '-q', '--orphan', 'freshness-state')
        git(self.work, 'rm', '-rq', '--cached', '.')
        state = {'heartbeats': {'actions': {'result': 'ok', 'end': '2026-12-17T17:09:13+00:00',
                                            'last_success': '2026-12-17T17:09:13+00:00'}},
                 'alerts': {'f1': {'kind': 'dead-link', 'subject': 'alpha', 'issue': 12,
                                   'closed_at': None}}}
        os.makedirs(os.path.join(self.work, 'freshness'), exist_ok=True)
        with open(os.path.join(self.work, 'freshness', 'state.json'), 'w') as handle:
            json.dump(state, handle)
        git(self.work, 'add', 'freshness/state.json')
        git(self.work, 'commit', '-q', '-m', 'state')
        git(self.work, 'checkout', '-q', '-f', 'main')
        git(self.tmp, 'clone', '-q', '--bare', self.work, self.catalog)
        git(self.catalog, 'config', 'uploadpack.allowAnySHA1InWant', 'true')
        self.mirror = os.path.join(self.tmp, 'mirror.git')
        git(self.tmp, 'clone', '-q', '--bare', self.catalog, self.mirror)
        self.bares = {A: self.make_consumer(A, self.catalog),
                      B: self.make_consumer(B, self.catalog)}
        self.consumers = [{'repo': A, 'path': SHARED, 'stage': 'canary'},
                          {'repo': B, 'path': SHARED, 'stage': 'canary'}]
        self.fake = FakeGitHub()
        self.lines = []

    def tearDown(self):
        # No test path ever reaches a merge, review or delete endpoint (BMP-4, INV-5).
        for method, path, _ in self.fake.calls:
            self.assertNotEqual(method, 'DELETE', path)
            self.assertIsNone(FORBIDDEN.search(path.split('?', 1)[0]), path)
            self.assertNotIn(TOKEN, path)

    def tag_catalog(self, tag, skills, probe=None):
        shutil.rmtree(os.path.join(self.work, 'skills'), True)
        shutil.rmtree(os.path.join(self.work, 'tools'), True)
        os.makedirs(os.path.join(self.work, 'tools'))
        shutil.copy(LINK_TOOL, os.path.join(self.work, 'tools', 'link-consumer'))
        if probe:
            # The tag's own link-consumer records whether it can see the token.
            with open(LINK_TOOL) as handle:
                source = handle.read()
            with open(os.path.join(self.work, 'tools', 'link-consumer'), 'w') as handle:
                handle.write('import os as _os\nopen(%r, "a").write(repr(sorted(k for k, v in _os.environ.items() '
                             'if k == "BUMP_TOKEN" or %r in v)) + "\\n")\n' % (probe, TOKEN) + source)
        entries = []
        for name, version in sorted(skills.items()):
            folder = os.path.join(self.work, 'skills', name)
            os.makedirs(folder)
            rows = [(v, 'release %s' % v) for v in ('1.0.0', '1.1.0', '1.2.0') if v <= version]
            text = skill_text(name, version, rows)
            with open(os.path.join(folder, 'SKILL.md'), 'w') as handle:
                handle.write(text)
            entries.append({'name': name, 'path': 'skills/' + name, 'version': version,
                            'consumers': 'all', 'files': {'SKILL.md': str(hash(text))}})
        with open(os.path.join(self.work, 'catalog.json'), 'w') as handle:
            json.dump({'version': 1, 'skills': entries, 'held': []}, handle)
        git(self.work, 'add', '-A')
        git(self.work, 'commit', '-q', '-m', 'catalog ' + tag)
        git(self.work, 'tag', '-a', '-m', tag, tag)

    def make_consumer(self, repo, catalog_url):
        work = os.path.join(self.tmp, repo.replace('/', '__') + '-work')
        os.makedirs(work)
        git(work, 'init', '-q')
        with open(os.path.join(work, 'README.md'), 'w') as handle:
            handle.write('consumer\n')
        git(work, 'add', 'README.md')
        git(work, 'commit', '-q', '-m', 'init')
        git(work, 'submodule', 'add', '-q', catalog_url, SHARED)
        git(os.path.join(work, SHARED), 'checkout', '-q', '--detach', T1)
        subprocess.run([sys.executable, '-B', LINK_TOOL, '--root', work], check=True,
                       stdout=subprocess.PIPE)
        git(work, 'add', '-A')
        git(work, 'commit', '-q', '-m', 'pin shared at ' + T1)
        bare = os.path.join(self.tmp, repo.replace('/', '__') + '.git')
        git(self.tmp, 'clone', '-q', '--bare', work, bare)
        return bare

    def run_tool(self, tag, token=TOKEN, dry_run=False, only=None, **kwargs):
        kwargs.setdefault('catalog_url', self.catalog)
        kwargs.setdefault('url_for', lambda repo: self.bares[repo])
        kwargs.setdefault('protocol_flags', TEST_FLAGS)
        kwargs.setdefault('transport', self.fake)
        kwargs.setdefault('excluded', ())
        kwargs.setdefault('author', AUTHOR)
        return runner.run(tag, self.consumers, token=token, dry_run=dry_run, only=only,
                          out=self.lines.append, **kwargs)

    def commit_of(self, tag):
        return git(self.catalog, 'rev-parse', tag + '^{commit}').strip()

    def branch_gitlink(self, repo):
        out = git(self.bares[repo], 'ls-tree', runner.BRANCH, SHARED).split()
        return out[2]

    def has_branch(self, repo):
        return bool(git(self.bares[repo], 'for-each-ref', runner.BRANCH_REF).strip())


class RunTests(BumpConsumersTestCase):

    def test_one_run_opens_one_pr_per_consumer(self):
        self.assertEqual(self.run_tool(T2), 0)
        for repo in (A, B):
            prs = self.fake.prs(repo)
            self.assertEqual(len(prs), 1, repo)
            self.assertEqual(prs[0]['title'], 'skills: bump shared to ' + T2)
            self.assertEqual(prs[0]['head']['ref'], 'skills/bump-shared')
            self.assertEqual(prs[0]['base']['ref'], 'main')
            self.assertEqual(self.branch_gitlink(repo), self.commit_of(T2))
            # The default branch never moves (INV-5).
            self.assertEqual(git(self.bares[repo], 'ls-tree', 'main', SHARED).split()[2],
                             self.commit_of(T1))
        posts = [c for c in self.fake.calls if c[0] == 'POST' and c[1].endswith('/pulls')]
        self.assertEqual(len(posts), 2)

    def test_newer_tag_updates_the_open_pr(self):
        self.run_tool(T2)
        numbers = {repo: self.fake.prs(repo)[0]['number'] for repo in (A, B)}
        self.lines.clear()
        self.assertEqual(self.run_tool(T3), 0)
        for repo in (A, B):
            prs = self.fake.prs(repo)
            self.assertEqual(len(prs), 1, repo)
            self.assertEqual(prs[0]['number'], numbers[repo])
            self.assertEqual(prs[0]['title'], 'skills: bump shared to ' + T3)
            self.assertIn('gamma', prs[0]['body'])
            self.assertIn('1.2.0', prs[0]['body'])
            self.assertEqual(self.branch_gitlink(repo), self.commit_of(T3))
        posts = [c for c in self.fake.calls if c[0] == 'POST' and c[1].endswith('/pulls')]
        self.assertEqual(len(posts), 2)
        self.assertTrue(all('updated PR' in line for line in self.lines), self.lines)

    def test_same_tag_twice_pushes_nothing_new(self):
        self.run_tool(T2)
        head = git(self.bares[A], 'rev-parse', runner.BRANCH).strip()
        self.lines.clear()
        self.assertEqual(self.run_tool(T2, only=A), 0)
        self.assertEqual(git(self.bares[A], 'rev-parse', runner.BRANCH).strip(), head)
        self.assertIn('already at ' + T2, self.lines[0])

    def test_label_is_repaired_on_a_rerun(self):
        self.run_tool(T2, only=A)
        self.assertEqual(self.fake.prs(A)[0]['labels'], [])
        self.fake.labels.add((A, 'skills-bump'))
        self.run_tool(T2, only=A)
        self.assertEqual(self.fake.prs(A)[0]['labels'], ['skills-bump'])

    def test_lines_name_the_pinned_and_tag_commits(self):
        self.run_tool(T2, only=A)
        self.assertIn('(pinned %s, tag %s)' % (self.commit_of(T1)[:12], self.commit_of(T2)[:12]),
                      self.lines[0])

    def test_tag_tool_never_sees_the_token(self):
        probe = os.path.join(self.tmp, 'probe.txt')
        T4 = 'v2026.12.04.1'
        self.tag_catalog(T4, {'alpha': '1.2.0', 'beta': '1.0.0'}, probe=probe)
        git(self.work, 'push', '-q', self.catalog, 'main', T4)
        with unittest.mock.patch.dict(os.environ, {'BUMP_TOKEN': TOKEN}):
            self.assertEqual(self.run_tool(T4, only=A), 0, self.lines)
            self.assertNotIn('BUMP_TOKEN', os.environ)
        with open(probe) as handle:
            seen = handle.read().splitlines()
        self.assertEqual(seen, ['[]', '[]'])  # write mode, then --check
        self.assertEqual(len(self.fake.prs(A)), 1)

    def test_other_submodule_url_is_never_fetched(self):
        keep = os.path.join(self.tmp, 'keep')
        os.makedirs(keep)
        self.bares[A] = self.make_consumer('other/a', self.mirror)
        self.assertEqual(self.run_tool(T2, only=A, workdir=keep), 1)
        clone = os.path.join(keep, A.replace('/', '__'))
        self.assertFalse(os.path.exists(os.path.join(clone, '.git', 'modules')))
        self.assertEqual(os.listdir(os.path.join(clone, SHARED)), [])

    def test_rerun_repairs_a_deleted_bump_branch(self):
        self.run_tool(T2, only=A)
        number = self.fake.prs(A)[0]['number']
        git(self.bares[A], 'update-ref', '-d', runner.BRANCH_REF)
        self.lines.clear()
        self.assertEqual(self.run_tool(T2, only=A), 0)
        self.assertEqual(self.branch_gitlink(A), self.commit_of(T2))
        self.assertEqual([pr['number'] for pr in self.fake.prs(A)], [number])

    def test_open_pr_into_another_base_is_not_reused(self):
        self.run_tool(T2, only=A)
        self.fake.prs(A)[0]['base']['ref'] = 'release'
        self.run_tool(T3, only=A)
        prs = self.fake.prs(A)
        self.assertEqual(len(prs), 2)
        self.assertEqual(prs[0]['title'], 'skills: bump shared to ' + T2)
        self.assertEqual(prs[1]['base']['ref'], 'main')

    def test_open_freshness_issues_reach_the_body(self):
        def issues(method, path, body):
            self.assertEqual(method, 'GET')
            self.assertIn('labels=freshness', path)
            return 200, [{'title': 'freshness: past-max-age: skills/beta/SKILL.md:age',
                          'html_url': 'https://github.com/owner/catalog/issues/5'},
                         {'title': 'freshness: dead-link: alpha', 'pull_request': {},
                          'html_url': 'https://github.com/owner/catalog/pull/6'}]
        self.run_tool(T2, only=A, issues_slug='owner/catalog', issues_transport=issues)
        body = self.fake.prs(A)[0]['body']
        self.assertIn('- beta: past-max-age https://github.com/owner/catalog/issues/5', body)
        self.assertNotIn('/pull/6', body)

    def test_an_older_tag_never_downgrades_the_open_pr(self):
        self.run_tool(T3, only=A)
        head = git(self.bares[A], 'rev-parse', runner.BRANCH).strip()
        self.lines.clear()
        self.assertEqual(self.run_tool(T2, only=A), 0)
        self.assertEqual(self.fake.prs(A)[0]['title'], 'skills: bump shared to ' + T3)
        self.assertEqual(git(self.bares[A], 'rev-parse', runner.BRANCH).strip(), head)
        self.assertIn('is at newer ' + T3, self.lines[0])

    def test_a_newer_branch_without_a_newer_pr_is_not_overwritten(self):
        # Another run pushed T3 after this run read the PR (still at T2).
        self.run_tool(T3, only=A)
        head = git(self.bares[A], 'rev-parse', runner.BRANCH).strip()
        self.fake.prs(A)[0]['title'] = 'skills: bump shared to ' + T1
        self.lines.clear()
        self.assertEqual(self.run_tool(T2, only=A), 0)
        self.assertEqual(git(self.bares[A], 'rev-parse', runner.BRANCH).strip(), head)
        self.assertIn('skills/bump-shared is at newer ' + T3, self.lines[0])

    def test_pr_is_not_edited_when_a_newer_run_pushed_after_this_one(self):
        self.run_tool(T2, only=A)
        number = self.fake.prs(A)[0]['number']
        real = runner.remote_head
        newer = []

        def racing(dest, url, env, flags=runner.PROTOCOL_FLAGS):
            # Another run pushes a newer commit between this push and the PATCH.
            work = os.path.join(self.tmp, 'race')
            git(self.tmp, 'clone', '-q', '-b', runner.BRANCH, self.bares[A], work)
            git(work, 'commit', '-q', '--allow-empty', '-m', 'skills: bump shared to ' + T3)
            git(work, 'push', '-q', '--force', 'origin', runner.BRANCH)
            newer.append(git(work, 'rev-parse', 'HEAD').strip())
            return real(dest, url, env, flags)
        with unittest.mock.patch.object(runner, 'remote_head', racing):
            self.assertEqual(self.run_tool(T3, only=A), 0)
        self.assertEqual(self.fake.prs(A)[0]['title'], 'skills: bump shared to ' + T2)
        self.assertEqual([pr['number'] for pr in self.fake.prs(A)], [number])
        self.assertEqual(git(self.bares[A], 'rev-parse', runner.BRANCH).strip(), newer[0])
        self.assertIn('moved after the push, PR #%d left to the newer run' % number, self.lines[-1])

    def test_push_lease_refuses_a_branch_moved_by_another_run(self):
        keep = os.path.join(self.tmp, 'keep')
        os.makedirs(keep)
        self.run_tool(T2, only=A, workdir=keep)
        head = git(self.bares[A], 'rev-parse', runner.BRANCH).strip()
        clone = os.path.join(keep, A.replace('/', '__'))
        git(clone, 'commit', '-q', '--allow-empty', '-m', 'other run')
        writer = runner.Writer(A, TOKEN, 'main', self.fake)
        with self.assertRaises(runner.BumpRunError):
            writer.push(clone, self.bares[A], runner.BRANCH_REF, runner.git_env(), expect='1' * 40)
        with self.assertRaises(runner.BumpRunError):
            writer.push(clone, self.bares[A], runner.BRANCH_REF, runner.git_env(), expect='')
        self.assertEqual(git(self.bares[A], 'rev-parse', runner.BRANCH).strip(), head)
        writer.push(clone, self.bares[A], runner.BRANCH_REF, runner.git_env(), expect=head)
        self.assertNotEqual(git(self.bares[A], 'rev-parse', runner.BRANCH).strip(), head)

    def test_unreadable_freshness_issues_open_nothing(self):
        def down(method, path, body):
            return 403, {'message': 'rate limited'}
        self.assertEqual(self.run_tool(T2, issues_slug='owner/catalog', issues_transport=down), 1)
        self.assertEqual(self.fake.calls, [])
        self.assertFalse(self.has_branch(A) or self.has_branch(B))
        self.lines.clear()
        self.assertEqual(self.run_tool(T2, token=None, only=A, issues_slug='owner/catalog',
                                       issues_transport=down), 0)
        self.assertIn('cannot read the open freshness issues', self.lines[1])

    def test_freshness_issues_are_paginated(self):
        pages = []

        def issues(method, path, body):
            page = int(path.rsplit('page=', 1)[1])
            pages.append(page)
            count = 100 if page == 1 else 1
            return 200, [{'title': 'freshness: dead-link: skills/alpha/SKILL.md:x%d' % i,
                          'html_url': 'https://github.com/owner/catalog/issues/%d' % (page * 1000 + i)}
                         for i in range(count)]
        found = runner.read_open_issues('owner/catalog', issues)
        self.assertEqual(pages, [1, 2])
        self.assertEqual(len(found), 101)
        self.assertEqual(found[0]['skill'], 'alpha')

    def test_failure_lines_name_the_pinned_commit(self):
        self.fake.fail_create = True
        self.assertEqual(self.run_tool(T2, only=A), 1)
        self.assertIn('(pinned %s, tag %s): failed: POST /pulls failed: 502'
                      % (self.commit_of(T1)[:12], self.commit_of(T2)[:12]), self.lines[0])

    def test_consumer_at_the_tag_gets_no_pr(self):
        self.assertEqual(self.run_tool(T1), 0)
        self.assertEqual(self.fake.pulls, {})
        self.assertFalse(self.has_branch(A))
        pinned = self.commit_of(T1)[:12]
        self.assertEqual(self.lines, ['%s (pinned %s, tag %s): already at %s, nothing to do'
                                      % (r, pinned, pinned, T1) for r in (A, B)])

    def test_part2_abort_opens_nothing_and_bumps_the_other(self):
        # consumer-a points its submodule at another URL: update() aborts.
        self.bares[A] = self.make_consumer('other/a', self.mirror)
        self.assertEqual(self.run_tool(T2), 1)
        self.assertEqual(self.fake.prs(A), [])
        self.assertEqual(len(self.fake.prs(B)), 1)
        self.assertFalse(self.has_branch(A))
        self.assertIn('%s: nothing opened: submodule URL not allowed' % A, self.lines)

    def test_body_and_commit_come_from_the_plan_and_the_bot_identity(self):
        self.run_tool(T2, only=A)
        body = self.fake.prs(A)[0]['body']
        self.assertIn('| alpha | 1.0.0 | 1.1.0 | 1.1.0: release 1.1.0 |', body)
        self.assertIn('- actions: ok at 2026-12-17T17:09:13+00:00', body)
        self.assertIn('- mac: unknown', body)
        # A local catalog URL has no GitHub slug, so the finding has no link.
        self.assertIn('- alpha: dead-link\n', body)
        log = git(self.bares[A], 'log', '-1', '--format=%an|%ae|%cn|%ce|%B', runner.BRANCH)
        self.assertTrue(log.startswith('%s|%s|%s|%s|skills: bump shared to %s'
                                       % (AUTHOR + AUTHOR + (T2,))), log)
        self.assertIn('BMP-4', log)
        changed = git(self.bares[A], 'diff', '--name-only', 'main', runner.BRANCH).split()
        self.assertEqual(changed, [SHARED])

    def test_bump_commit_credits_the_owner_once(self):
        """BMP-1, BMP-3: the trailer is on the commit, not in the PR title or body."""
        trailer = 'Co-authored-by: Kenny <29928292+kennylhilljr@users.noreply.github.com>'
        for tag in (T2, T3):  # the first commit, then the newer tag's
            self.assertEqual(self.run_tool(tag, only=A), 0, self.lines)
            message = git(self.bares[A], 'log', '-1', '--format=%B', runner.BRANCH).rstrip('\n')
            self.assertTrue(message.endswith('\n\n' + trailer), message)
            self.assertEqual(message.count(trailer), 1, message)
            self.assertEqual(git(self.bares[A], 'log', '-1', '--format=%s', runner.BRANCH).strip(),
                             'skills: bump shared to ' + tag)
            pr = self.fake.prs(A)[0]
            self.assertNotIn(trailer, pr['title'])
            self.assertNotIn(trailer, pr['body'])

    def test_label_only_when_the_consumer_has_it(self):
        self.fake.labels.add((A, 'skills-bump'))
        self.run_tool(T2)
        self.assertEqual(self.fake.prs(A)[0]['labels'], ['skills-bump'])
        self.assertEqual(self.fake.prs(B)[0]['labels'], [])

    def test_no_token_forces_dry_run(self):
        self.assertEqual(self.run_tool(T2, token=None), 0)
        self.assertEqual(self.fake.calls, [])
        self.assertFalse(self.has_branch(A) or self.has_branch(B))
        self.assertIn('BUMP_TOKEN is not set, dry run', self.lines[0])
        planned = [l for l in self.lines if 'dry run: would open or update' in l]
        self.assertEqual(len(planned), 2)
        self.assertIn('"skills: bump shared to %s"' % T2, planned[0])

    def test_token_never_in_output_config_or_url(self):
        keep = os.path.join(self.tmp, 'keep')
        os.makedirs(keep)
        self.assertEqual(self.run_tool(T2, only=A, workdir=keep), 0)
        clone = os.path.join(keep, A.replace('/', '__'))
        self.assertNotIn(TOKEN, '\n'.join(self.lines))
        self.assertEqual(git(clone, 'remote', 'get-url', 'origin').strip(), self.bares[A])
        for root, _, files in os.walk(os.path.join(clone, '.git')):
            for name in files:
                if name == 'config' or name.endswith('.config'):
                    with open(os.path.join(root, name), encoding='utf-8', errors='replace') as h:
                        self.assertNotIn(TOKEN, h.read())
        with open(os.path.join(self.bares[A], 'config')) as handle:
            self.assertNotIn(TOKEN, handle.read())
        for method, path, body in self.fake.calls:
            self.assertNotIn(TOKEN, json.dumps(body or {}))

    def test_consumer_limits_the_run_and_refuses_unlisted(self):
        self.assertEqual(self.run_tool(T2, only=B), 0)
        self.assertEqual(self.fake.prs(A), [])
        self.assertEqual(len(self.fake.prs(B)), 1)
        self.lines.clear()
        self.assertEqual(self.run_tool(T2, only='owner/not-listed'), 2)
        self.assertEqual(self.lines, ['bump-consumers: owner/not-listed is not listed in consumers.json, refused'])

    def test_bad_tag_is_a_usage_error(self):
        self.assertEqual(self.run_tool('latest'), 2)
        self.assertEqual(self.fake.calls, [])

    def test_production_flags_refuse_a_local_clone(self):
        self.assertEqual(self.run_tool(T2, only=A, protocol_flags=runner.PROTOCOL_FLAGS,
                                       freshness={'actions': None, 'mac': None, 'open': []}), 1)
        self.assertEqual(self.fake.calls, [])
        self.assertTrue(self.lines[0].startswith(A + ': '), self.lines)

    def test_missing_author_refuses_a_real_run(self):
        self.assertEqual(self.run_tool(T2, author=(None, None)), 2)
        self.assertEqual(self.fake.calls, [])

    def test_unlisted_cli_consumer_exits_2(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status = runner.main(['--tag', T2, '--consumer', 'owner/not-listed'])
        self.assertEqual(status, 2)
        self.assertIn('not listed in consumers.json', out.getvalue())


class WriterTests(unittest.TestCase):

    def setUp(self):
        self.fake = FakeGitHub()
        self.writer = runner.Writer(A, TOKEN, 'main', self.fake)

    def tearDown(self):
        self.assertEqual(self.fake.calls, [])

    def test_refuses_a_push_to_the_default_branch(self):
        for ref in ('refs/heads/main', 'main', 'refs/heads/other', 'refs/tags/v1',
                    ':refs/heads/skills/bump-shared', '+refs/heads/skills/bump-shared'):
            with self.assertRaises(runner.RefusedWrite, msg=ref):
                self.writer.push('nonexistent', 'https://github.com/owner/consumer-a.git', ref, {})

    def test_refuses_a_default_branch_named_like_the_bump_branch(self):
        writer = runner.Writer(A, TOKEN, 'skills/bump-shared', self.fake)
        with self.assertRaises(runner.RefusedWrite):
            writer.check_ref(runner.BRANCH_REF)

    def test_refuses_a_token_in_the_push_url(self):
        with self.assertRaises(runner.RefusedWrite):
            self.writer.push('nonexistent', 'https://x:%s%sgithub.com/owner/a.git' % (TOKEN, chr(64)),
                             runner.BRANCH_REF, {})

    def test_refuses_merge_calls(self):
        for method, rel in (('PUT', '/pulls/7/merge'), ('POST', '/merges'),
                            ('PUT', '/pulls/7/merge?x=1')):
            with self.assertRaises(runner.RefusedWrite):
                self.writer.request(method, rel, {'merge_method': 'squash'})

    def test_refuses_approve_and_any_review(self):
        for method, rel in (('POST', '/pulls/7/reviews'), ('PUT', '/pulls/7/reviews/1/events'),
                            ('POST', '/pulls/7/reviews/1/events')):
            with self.assertRaises(runner.RefusedWrite):
                self.writer.request(method, rel, {'event': 'APPROVE'})

    def test_refuses_ref_deletes_and_ref_writes(self):
        for method, rel in (('DELETE', '/git/refs/heads/skills/bump-shared'),
                            ('DELETE', '/git/refs/heads/main'),
                            ('PATCH', '/git/refs/heads/main'),
                            ('POST', '/git/refs'),
                            ('PUT', '/contents/README.md'),
                            ('DELETE', '/labels/skills-bump')):
            with self.assertRaises(runner.RefusedWrite, msg=rel):
                self.writer.request(method, rel, {'sha': '0' * 40, 'force': True})

    def test_pr_writes_are_shaped(self):
        with self.assertRaises(runner.RefusedWrite):
            self.writer.request('POST', '/pulls', {'title': 't', 'body': 'b', 'head': 'main', 'base': 'x'})
        with self.assertRaises(runner.RefusedWrite):
            self.writer.request('PATCH', '/pulls/7', {'state': 'closed'})
        with self.assertRaises(runner.RefusedWrite):
            self.writer.request('PATCH', '/pulls/7', {'base': 'other'})

    def test_repr_and_errors_hide_the_token(self):
        self.assertNotIn(TOKEN, repr(self.writer))

        def broken(method, path, body):
            raise RuntimeError('boom ' + TOKEN)
        writer = runner.Writer(A, TOKEN, 'main', broken)
        with self.assertRaises(runner.GitHubError) as caught:
            writer.request('GET', '/pulls')
        self.assertNotIn(TOKEN, str(caught.exception))


if __name__ == '__main__':
    unittest.main()
