"""Invariants of the CI workflows that keep the scrub secret away from PR code.

See DESIGN 4.1. Text checks only (standard library, no YAML parser).
"""

import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / '.github' / 'workflows'
GATE = WORKFLOWS / 'gate.yml'
CATALOG = WORKFLOWS / 'catalog.yml'
FRESHNESS = WORKFLOWS / 'freshness.yml'
BUMP = WORKFLOWS / 'bump.yml'

_USES = re.compile(r'^\s*(?:-\s+)?uses:\s*(\S+)', re.MULTILINE)
_PINNED = re.compile(r'^[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40}$')
_JOB = re.compile(r'^  ([A-Za-z0-9_-]+):\s*$', re.MULTILINE)
_PR_EVENTS = re.compile(r'^\s*(pull_request|pull_request_target|pull_request_review|pull_request_review_comment|issue_comment)\s*:', re.MULTILINE)


def _workflow_files():
    return sorted(p for p in WORKFLOWS.iterdir() if p.suffix in ('.yml', '.yaml'))


def _jobs(text):
    body = text.split('\njobs:\n', 1)[1]
    return _JOB.findall(body)


def _job_texts(text):
    """Map each job name to its text."""
    body = text.split('\njobs:\n', 1)[1]
    parts = re.split(r'^  ([A-Za-z0-9_-]+):\s*$', body, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2]))


def _steps(text):
    """Map 'job/step name' to the step's text, for steps that start with `- name:`.

    A step ends at the next step or at the end of its job.
    """
    steps = {}
    for job, body in _job_texts(text).items():
        parts = re.split(r'^      - name: ', body, flags=re.MULTILINE)
        for p in parts[1:]:
            steps['%s/%s' % (job, p.split('\n', 1)[0].strip())] = p
    return steps


class WorkflowTests(unittest.TestCase):
    def test_every_action_is_pinned_to_a_commit(self):
        for path in _workflow_files():
            for ref in _USES.findall(path.read_text()):
                self.assertRegex(ref, _PINNED, '%s: %s' % (path.name, ref))

    def test_only_gate_freshness_and_bump_read_secrets(self):
        readers = [p.name for p in _workflow_files() if '${{ secrets.' in p.read_text()]
        self.assertEqual(sorted(readers), ['bump.yml', 'freshness.yml', 'gate.yml'])

    def test_secret_workflow_has_no_pr_trigger(self):
        text = GATE.read_text()
        on_block = text.split('\non:\n', 1)[1].split('\n\n', 1)[0]
        self.assertEqual(_PR_EVENTS.findall(on_block), [])
        self.assertIn('workflow_run:', on_block)
        self.assertIn('workflows: [catalog]', on_block)

    def test_secrets_only_where_they_are_needed(self):
        text = GATE.read_text()
        self.assertEqual(text.count('${{ secrets.'), 2)
        self.assertEqual(text.count('${{ secrets.PRIVATE_REPOS }}'), 1)
        self.assertEqual(text.count('${{ secrets.GATE_APP_PRIVATE_KEY }}'), 1)
        steps = _steps(text)
        scrub = [s for s in steps.values() if '${{ secrets.PRIVATE_REPOS }}' in s]
        self.assertEqual(len(scrub), 1)
        self.assertIn('python3 -I base/tools/scrub.py --private-repos', scrub[0])
        mint = [s for s in steps.values() if '${{ secrets.GATE_APP_PRIVATE_KEY }}' in s]
        self.assertEqual(len(mint), 1)
        self.assertIn('uses: actions/create-github-app-token@', mint[0])
        self.assertIn('permission-checks: write', mint[0])
        self.assertNotIn('head/tools', text)

    def test_secrets_only_in_gate_environment_jobs(self):
        jobs = _job_texts(GATE.read_text())
        self.assertEqual(sorted(jobs), ['checks', 'report', 'scrub'])
        for name, job in jobs.items():
            has_key = 'GATE_APP_PRIVATE_KEY }}' in job
            self.assertEqual(has_key, name == 'report', name)
            has_list = 'PRIVATE_REPOS }}' in job
            self.assertEqual(has_list, name == 'scrub', name)
        # Both secrets are `gate` environment secrets; only main may deploy
        # to `gate`, so the jobs that read them must run in it.
        self.assertIn('\n    environment: gate\n', jobs['report'])
        self.assertIn('\n    environment: gate\n', jobs['scrub'])
        self.assertNotIn('environment:', jobs['checks'])
        self.assertIn('needs: [checks, scrub]', jobs['report'])

    def test_scrub_job_has_minimal_permissions(self):
        scrub = _job_texts(GATE.read_text())['scrub']
        perms = scrub.split('\n    permissions:\n', 1)[1].split('\n    env:\n', 1)[0]
        self.assertEqual(perms.strip(), 'contents: read')

    def test_mains_tools_check_the_head_files(self):
        checks = _job_texts(GATE.read_text())['checks']
        self.assertIn('python3 -I base/tools/lint.py head', checks)
        self.assertIn('python3 -I base/tools/catalog.py --root head --check', checks)
        self.assertIn('skills-ref validate', checks)
        self.assertIn('working-directory: head', checks)
        self.assertIn('base/schema/frontmatter.schema.json', checks)
        self.assertNotIn('${{ secrets.', checks)

    def test_catalog_yml_runs_only_the_unit_tests(self):
        text = CATALOG.read_text()
        self.assertIn('python3 -B -m unittest discover -s tests -t .', text)
        for tool in ('tools/lint.py', 'tools/catalog.py', 'skills-ref', 'scrub'):
            self.assertNotIn(tool, text.split('\njobs:\n', 1)[1], tool)

    def test_gate_needs_every_result(self):
        report = _job_texts(GATE.read_text())['report']
        for name in ('CATALOG_CONCLUSION', 'CHECKS_RESULT', 'SCRUB_RESULT'):
            self.assertIn('[ "${%s}" = "success" ]' % name, report)

    def test_no_event_values_in_run_scripts(self):
        text = GATE.read_text()
        for name, step in _steps(text).items():
            run = step.split('        run: |', 1)
            if len(run) == 2:
                self.assertNotIn('${{', run[1], name)

    def test_only_gate_yml_posts_gate(self):
        self.assertNotIn('gate', _jobs(GATE.read_text()))
        self.assertIn('-f name=gate', GATE.read_text())
        for path in _workflow_files():
            self.assertNotIn('gate', _jobs(path.read_text()), path.name)

    def test_gate_listens_to_catalog_yml(self):
        self.assertIn('name: catalog\n', CATALOG.read_text())
        self.assertIn("'.github/workflows/catalog.yml'", GATE.read_text())
        text = GATE.read_text()
        # A prefix without "/" would also match a sibling workflow file a PR
        # can add, named catalog.yml plus "@" and more characters.
        self.assertNotIn("'.github/workflows/catalog.yml@'", text)
        for job in _job_texts(text).values():
            self.assertIn("github.event.workflow_run.path == '.github/workflows/catalog.yml'", job)
            self.assertIn("startsWith(github.event.workflow_run.path, '.github/workflows/catalog.yml@refs/')", job)

    def test_private_name_pass_output_is_withheld(self):
        scrub = [s for s in _steps(GATE.read_text()).values() if '${{ secrets.PRIVATE_REPOS' in s][0]
        line = [l for l in scrub.splitlines() if '--private-repos "${list}"' in l]
        self.assertEqual(len(line), 1)
        self.assertIn('> /dev/null 2>&1', line[0])


def _permissions(job):
    """The lines of a job's `permissions:` block, stripped."""
    block = job.split('\n    permissions:', 1)[1]
    first, rest = block.split('\n', 1)
    if first.strip():
        return [first.strip()]
    lines = []
    for line in rest.split('\n'):
        if not line.startswith('      '):
            break
        lines.append(line.strip())
    return lines


class FreshnessWorkflowTests(unittest.TestCase):
    """The nightly Actions half of the freshness bot (FRS-20, FRS-26; DESIGN 4.1, 5)."""

    def setUp(self):
        self.text = FRESHNESS.read_text()
        self.jobs = _job_texts(self.text)

    def test_every_action_is_pinned_with_a_version_comment(self):
        lines = [l for l in self.text.splitlines() if re.match(r'^\s*(?:-\s+)?uses:', l)]
        self.assertEqual(len(lines), 3)
        for line in lines:
            self.assertRegex(line, r'uses: [A-Za-z0-9_./-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+$')

    def test_schedule_and_dispatch_only(self):
        on_block = self.text.split('\non:\n', 1)[1].split('\n\n', 1)[0]
        self.assertEqual(_PR_EVENTS.findall(on_block), [])
        self.assertNotIn('push', on_block)
        self.assertIn('- cron: "0 11 * * *"', on_block)
        self.assertIn('workflow_dispatch:', on_block)
        self.assertEqual(re.findall(r'^  ([a-z_]+):', on_block, re.MULTILINE), ['schedule', 'workflow_dispatch'])

    def test_least_permissions(self):
        self.assertIn('\npermissions: {}\n', self.text)
        self.assertEqual(sorted(self.jobs), ['nightly', 'preflight'])
        self.assertEqual(_permissions(self.jobs['nightly']), ['contents: read'])
        self.assertEqual(_permissions(self.jobs['preflight']), ['actions: read'])
        self.assertIn('\n    timeout-minutes: 30\n', self.jobs['nightly'])

    def test_secret_only_in_the_freshness_environment_job(self):
        self.assertEqual(self.text.count('${{ secrets.'), 2)
        self.assertEqual(self.text.count('${{ secrets.FRESHNESS_APP_PRIVATE_KEY }}'), 1)
        self.assertEqual(self.text.count('${{ secrets.FRESHNESS_PRIVATE_REPOS }}'), 1)
        self.assertNotIn('secrets.', self.jobs['preflight'])
        self.assertNotIn('environment:', self.jobs['preflight'])
        self.assertIn('\n    environment: freshness\n', self.jobs['nightly'])
        self.assertIn("needs.preflight.outputs.ready == 'true'", self.jobs['nightly'])
        self.assertIn("github.ref == 'refs/heads/main'", self.jobs['nightly'])
        steps = _steps(self.text)
        mint = [s for s in steps.values() if 'secrets.FRESHNESS_APP_PRIVATE_KEY' in s]
        self.assertEqual(len(mint), 1)
        self.assertIn('uses: actions/create-github-app-token@', mint[0])
        self.assertIn('client-id: ${{ vars.FRESHNESS_APP_CLIENT_ID }}', mint[0])
        self.assertIn('repositories: skills-catalog', mint[0])
        perms = sorted(re.findall(r'permission-([a-z-]+): (\w+)', mint[0]))
        self.assertEqual(perms, [('contents', 'write'), ('issues', 'write'), ('pull-requests', 'write')])
        self.assertNotIn('FRESHNESS_PRIVATE_REPOS', mint[0])
        listed = [n for n, s in steps.items() if 'secrets.FRESHNESS_PRIVATE_REPOS' in s]
        self.assertEqual(listed, ['nightly/Run the Actions half'])
        run = steps['nightly/Run the Actions half']
        env, script = run.split('\n        run: ', 1)
        self.assertIn('\n          FRESHNESS_PRIVATE_REPOS: ${{ secrets.FRESHNESS_PRIVATE_REPOS }}', env)
        self.assertNotIn('FRESHNESS_PRIVATE_REPOS', script)

    def test_runs_the_actions_half_without_pushing(self):
        steps = _steps(self.text)
        run = steps['nightly/Run the Actions half']
        self.assertIn('run: python3 -B -m freshness.run --half actions\n', run + '\n')
        self.assertIn('FRESHNESS_TOKEN: ${{ steps.app.outputs.token }}', run)
        checkout = steps['nightly/Check out main']
        self.assertIn('persist-credentials: false', checkout)
        self.assertNotIn('git push', self.text)
        self.assertNotIn('--dry-run', self.text)
        self.assertNotIn('pull_request', self.text.split('\njobs:\n', 1)[1])

    def test_no_job_named_gate(self):
        self.assertNotIn('gate', _jobs(self.text))
        self.assertNotIn('name=gate', self.text)

    def test_no_event_values_in_run_scripts(self):
        for name, step in _steps(self.text).items():
            for part in re.split(r'\n        run: ', step)[1:]:
                self.assertNotIn('${{', part.split('\n      - name:', 1)[0], name)


def _run_script(step):
    """The dedented shell script of a step's `run: |` block."""
    return textwrap.dedent(step.split('        run: |\n', 1)[1])


def _git(cwd, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@users.noreply.github.com',
               GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@users.noreply.github.com',
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
    return subprocess.run(['git', '-c', 'init.defaultBranch=main', '-c', 'tag.gpgSign=false',
                           '-c', 'commit.gpgSign=false'] + list(args), cwd=cwd, env=env,
                          check=True, capture_output=True, text=True).stdout.strip()


class BumpWorkflowTests(unittest.TestCase):
    """The tag-triggered bump run (BMP-1; DESIGN 8, 4.1, 4.4)."""

    def setUp(self):
        self.text = BUMP.read_text()
        self.jobs = _job_texts(self.text)
        self.steps = _steps(self.text)

    def _step_index(self, name):
        return list(self.steps).index(name)

    def test_every_action_is_pinned_with_a_version_comment(self):
        lines = [l for l in self.text.splitlines() if re.match(r'^\s*(?:-\s+)?uses:', l)]
        self.assertEqual(len(lines), 3)
        for line in lines:
            self.assertRegex(line, r'uses: [A-Za-z0-9_./-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+$')

    def test_runs_only_on_v_tags_and_dispatch(self):
        on_block = self.text.split('\non:\n', 1)[1].split('\n\n', 1)[0]
        self.assertEqual(_PR_EVENTS.findall(on_block), [])
        self.assertEqual(re.findall(r'^  ([a-z_]+):', on_block, re.MULTILINE), ['push', 'workflow_dispatch'])
        push = on_block.split('  push:\n', 1)[1].split('  workflow_dispatch:', 1)[0]
        self.assertEqual(push.strip(), "tags: ['v*']")
        dispatch = on_block.split('  workflow_dispatch:\n', 1)[1]
        self.assertEqual(re.findall(r'^      ([a-z_]+):', dispatch, re.MULTILINE), ['tag'])
        self.assertNotIn('schedule', on_block)
        self.assertNotIn('branches', on_block)

    def test_least_permissions_and_the_bump_environment(self):
        self.assertIn('\npermissions: {}\n', self.text)
        self.assertEqual(sorted(self.jobs), ['bump', 'preflight'])
        self.assertEqual(_permissions(self.jobs['bump']), ['contents: read'])
        self.assertEqual(_permissions(self.jobs['preflight']), ['actions: read'])
        self.assertIn('\n    environment: bump\n', self.jobs['bump'])
        self.assertNotIn('environment:', self.jobs['preflight'])
        self.assertNotIn('secrets.', self.jobs['preflight'])
        self.assertIn("needs.preflight.outputs.ready == 'true'", self.jobs['bump'])

    def test_skips_with_a_notice_without_the_environment(self):
        check = self.steps['preflight/Check that the bump environment exists']
        self.assertIn('environments/bump', check)
        self.assertIn("grep -q 'HTTP 404'", check)
        self.assertIn('::notice::', check)
        self.assertIn('echo "ready=false"', check)

    def test_key_only_in_the_token_step_and_token_only_in_the_run_step(self):
        self.assertEqual(self.text.count('${{ secrets.'), 1)
        mint = self.steps['bump/Mint a token of the bump App']
        self.assertIn('private-key: ${{ secrets.BUMP_APP_PRIVATE_KEY }}', mint)
        self.assertIn('client-id: ${{ vars.BUMP_APP_CLIENT_ID }}', mint)
        self.assertIn('repositories: ${{ steps.consumers.outputs.repos }}', mint)
        perms = sorted(re.findall(r'permission-([a-z-]+): (\w+)', mint))
        self.assertEqual(perms, [('contents', 'write'), ('pull-requests', 'write')])
        with_token = [n for n, s in self.steps.items() if 'steps.app.outputs.token' in s or 'BUMP_TOKEN' in s]
        self.assertEqual(with_token, ['bump/Open or update the bump PRs'])
        run = self.steps['bump/Open or update the bump PRs']
        env, script = run.split('\n        run: ', 1)
        self.assertIn('\n          BUMP_TOKEN: ${{ steps.app.outputs.token }}', env)
        self.assertEqual(script.strip(), 'python3 tools/bump-consumers --tag "${TAG}"')
        self.assertEqual(self.text.split('\njobs:\n', 1)[1].count('BUMP_TOKEN'), 1)

    def test_the_tag_is_checked_before_any_token_is_minted(self):
        self.assertLess(self._step_index('bump/Check out the tag'),
                        self._step_index('bump/Refuse a tag that is not reviewed'))
        self.assertLess(self._step_index('bump/Refuse a tag that is not reviewed'),
                        self._step_index('bump/Mint a token of the bump App'))
        checkout = self.steps['bump/Check out the tag']
        self.assertIn('ref: refs/tags/${{ steps.tag.outputs.tag }}', checkout)
        readme = (ROOT / 'README.md').read_text().split('## Bump bot (M5)', 1)[1].split('\n## ', 1)[0]
        self.assertIn('tag ruleset for `v*`', readme)
        self.assertIn('persist-credentials: false', checkout)
        self.assertNotIn('git push', self.text)
        self.assertNotIn('--dry-run', self.text.split('\njobs:\n', 1)[1])

    def test_no_job_named_gate(self):
        self.assertNotIn('gate', _jobs(self.text))
        self.assertNotIn('name=gate', self.text)

    def test_no_event_values_in_run_scripts(self):
        for name, step in self.steps.items():
            for part in re.split(r'\n        run: ', step)[1:]:
                self.assertNotIn('${{', part, name)

    def test_resolve_step_accepts_only_release_tags(self):
        script = _run_script(self.steps['bump/Resolve the tag'])
        for event, ref, tag, ok in (('push', 'v2026.12.17.1', '', True),
                                    ('workflow_dispatch', 'v2026.12.17.2', 'v2026.12.17.2', True),
                                    ('push', 'v1', '', False),
                                    ('push', 'v2026.12.17.1\ntag=v9', '', False),
                                    ('workflow_dispatch', 'main', 'v2026.12.17.2', False),
                                    ('workflow_dispatch', 'v2026.12.17.1', 'v2026.12.17.2', False)):
            with tempfile.TemporaryDirectory() as tmp:
                out = os.path.join(tmp, 'out')
                proc = subprocess.run(['bash', '-e', '-c', script], capture_output=True, text=True,
                                      env=dict(os.environ, EVENT_NAME=event, REF_NAME=ref, INPUT_TAG=tag,
                                               GITHUB_OUTPUT=out))
                self.assertEqual(proc.returncode == 0, ok, (event, ref, tag, proc.stdout))
                if ok:
                    with open(out) as handle:
                        self.assertEqual(handle.read(), 'tag=%s\n' % ref)


@unittest.skipUnless(shutil.which('git') and shutil.which('bash'), 'needs git and bash')
class BumpTagTrustTests(unittest.TestCase):
    """The tag check of bump.yml, run against real repositories (DESIGN 4.4)."""

    @classmethod
    def setUpClass(cls):
        cls.script = _run_script(_steps(BUMP.read_text())['bump/Refuse a tag that is not reviewed'])
        cls.tmp = tempfile.mkdtemp()
        work = os.path.join(cls.tmp, 'work')
        os.mkdir(work)
        _git(work, 'init', '-q')
        _git(work, 'commit', '-q', '--allow-empty', '-m', 'one')
        _git(work, 'tag', '-a', '-m', 'release', 'v2026.12.17.1')
        _git(work, 'tag', 'v2026.12.17.2')  # lightweight, on main
        _git(work, 'checkout', '-q', '-b', 'side')
        _git(work, 'commit', '-q', '--allow-empty', '-m', 'unreviewed')
        _git(work, 'tag', '-a', '-m', 'release', 'v2026.12.17.3')  # annotated, not on main
        _git(work, 'checkout', '-q', 'main')
        _git(work, 'commit', '-q', '--allow-empty', '-m', 'two')
        cls.origin = os.path.join(cls.tmp, 'origin.git')
        _git(cls.tmp, 'clone', '-q', '--bare', work, cls.origin)
        _git(cls.origin, 'branch', '-q', '-D', 'side')

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def _check(self, tag, head=None):
        clone = tempfile.mkdtemp(dir=self.tmp)
        _git(clone, 'init', '-q')
        _git(clone, 'remote', 'add', 'origin', self.origin)
        _git(clone, 'fetch', '-q', '--no-tags', 'origin', '+refs/tags/%s:refs/tags/%s' % (tag, tag),
             '+refs/heads/main:refs/remotes/origin/main')
        _git(clone, 'checkout', '-q', '--detach', head or 'refs/tags/%s^{commit}' % tag)
        # A checkout that kept only the commit, as a tag push checkout may.
        _git(clone, 'tag', '-f', tag, 'refs/tags/%s^{commit}' % tag)
        proc = subprocess.run(['bash', '-e', '-c', self.script], cwd=clone, capture_output=True, text=True,
                              env=dict(os.environ, TAG=tag, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1'))
        return proc.returncode, proc.stdout + proc.stderr

    def test_annotated_tag_on_main_passes(self):
        code, out = self._check('v2026.12.17.1')
        self.assertEqual(code, 0, out)

    def test_lightweight_tag_is_refused(self):
        code, out = self._check('v2026.12.17.2')
        self.assertNotEqual(code, 0)
        self.assertIn('tag is not reviewed', out)

    def test_a_checkout_of_another_commit_is_refused(self):
        code, out = self._check('v2026.12.17.1', head='refs/remotes/origin/main')
        self.assertNotEqual(code, 0)
        self.assertIn("not the tag's commit", out)

    def test_tag_not_on_main_is_refused(self):
        code, out = self._check('v2026.12.17.3')
        self.assertNotEqual(code, 0)
        self.assertIn('tag is not reviewed', out)


class FreshnessPrivateListDocTests(unittest.TestCase):
    """FRS-29, FRS-30: the private repo list setup and its fail-closed rule are documented."""

    def setUp(self):
        self.design = (ROOT / 'docs' / 'DESIGN.md').read_text()
        self.spec = (ROOT / 'docs' / 'SPEC.md').read_text()

    def _row(self, rid):
        rows = [line for line in self.spec.splitlines() if line.startswith('| %s |' % rid)]
        self.assertEqual(len(rows), 1, rid)
        return rows[0]

    def test_design_documents_the_secret_and_the_fallback(self):
        setup = self.design.split('**Setup of the nightly job (FRS-30).**', 1)[1].split('\n\n', 1)[0]
        for needle in ('`freshness` environment', 'FRESHNESS_APP_CLIENT_ID', 'FRESHNESS_APP_PRIVATE_KEY',
                       'FRESHNESS_PRIVATE_REPOS', 'one per line', "`gate`'s `PRIVATE_REPOS`",
                       'private-repos.txt', '`main` only'):
            self.assertIn(needle, setup)
        fallback = self.design.split('**No list, no PR.**', 1)[1].split('\n\n', 1)[0]
        for needle in ('fails closed', 'issue without files', 'dry run', 'one fixed notice'):
            self.assertIn(needle, fallback)

    def test_spec_rows_state_the_policy(self):
        self.assertIn('*Superseded by FRS-29.*', self._row('FRS-12'))
        self.assertIn('*Superseded by FRS-30.*', self._row('FRS-20'))
        frs20 = self._row('FRS-30')
        self.assertIn('no other authentication credentials', frs20)
        self.assertIn('FRESHNESS_PRIVATE_REPOS', frs20)
        self.assertIn('as an issue without files', frs20)
        self.assertIn('private repo list', self._row('FRS-29'))


if __name__ == '__main__':
    unittest.main()
