#!/usr/bin/env python3
"""Tests for the `claude plugin eval` with-and-without delta (EVL-9).

No test runs a real CLI or touches the network: a fake `claude` on a temp
PATH answers `--version`, `auth status --json` and `plugin eval --help`, and
for `plugin eval <plugin>` records its argv, environment and the plugin's
files, then writes the recorded result fixture to the `--json` path.
"""

import json
import os
import shutil
import stat
import sys
import tempfile
import textwrap
import time
import unittest

from freshness.evals import execute, plugin_eval

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE = os.path.join(_ROOT, 'tests', 'fixtures', 'evals', 'plugin', 'result.json')

FAKE = textwrap.dedent('''\
    #!{python}
    import json, os, shutil, sys
    here = os.path.dirname(os.path.abspath(__file__))
    conf = json.load(open(os.path.join(here, 'fake.json')))
    args = sys.argv[1:]
    def log(kind, **extra):
        with open(conf['log'], 'a') as handle:
            handle.write(json.dumps(dict(kind=kind, argv=args, env=dict(os.environ), **extra)) + '\\n')
    if args == ['--version']:
        log('version')
        print(conf['version'])
        sys.exit(0)
    if args == ['auth', 'status', '--json']:
        print(json.dumps({{'loggedIn': True, 'authMethod': 'claude.ai'}}))
        sys.exit(0)
    if args[:3] == ['plugin', 'eval', '--help']:
        log('help')
        sys.exit(conf['help_exit'])
    if args[:2] == ['plugin', 'eval']:
        plugin = args[2]
        files = []
        for base, dirs, names in os.walk(plugin):
            for name in names:
                files.append(os.path.relpath(os.path.join(base, name), plugin))
        texts = {{f: open(os.path.join(plugin, f)).read() for f in files if f.startswith('evals/')}}
        log('eval', cwd=os.getcwd(), files=sorted(files), texts=texts)
        if conf.get('eval_sleep'):
            import subprocess, time
            child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
            open(conf['log'] + '.child', 'w').write(str(child.pid))
            time.sleep(conf['eval_sleep'])
        shutil.copy(conf['fixture'], args[args.index('--json') + 1])
        sys.exit(conf.get('eval_exit', 0))
    sys.exit(3)
''')

EVALS = {
    'version': 1,
    'positive': [{'id': 'p1', 'prompt': 'My agent loops on one tool.'}],
    'negative': [{'id': 'n1', 'prompt': 'Scaffold a new agent.', 'near': 'new-agent'}],
    'execution': [
        {'id': 'e1', 'prompt': 'Explain the first checks.', 'network': [],
         'expectations': ['Names the schema check', 'Gives a fix']},
        {'id': 'e2', 'prompt': 'Fix agent.py.', 'fixture': 'looping-agent', 'network': [],
         'expectations': ['Cites agent.py']},
    ],
}


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write(text)


def _skill(root, rel, name):
    _write(os.path.join(root, rel, name, 'SKILL.md'),
           '---\nname: %s\ndescription: Use when testing %s.\n---\nbody\n' % (name, name))


class PluginEvalTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='evals-plugin-')
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.catalog = os.path.join(self.tmp, 'catalog')
        _skill(self.catalog, 'skills', 'agent-debug')
        _skill(self.catalog, 'skills', 'beta')
        _write(os.path.join(self.catalog, 'skills', 'agent-debug', 'references', 'notes.md'), 'notes\n')
        _write(os.path.join(self.catalog, 'skills', 'agent-debug', 'evals.json'), json.dumps(EVALS))
        _write(os.path.join(self.catalog, 'skills', 'agent-debug', 'evals', 'looping-agent', 'agent.py'), 'x\n')
        _skill(self.catalog, '.held', 'sdd-held')
        _skill(self.catalog, '.held', 'zz-canary')
        _write(os.path.join(self.catalog, '.held', 'zz-canary', 'evals.json'),
               json.dumps({'version': 1, 'positive': [{'id': 'p1', 'prompt': 'canary'}]}))
        self.bin = os.path.join(self.tmp, 'iwb-bin')
        self.log = os.path.join(self.tmp, 'calls.jsonl')
        fake = os.path.join(self.bin, 'claude')
        _write(fake, FAKE.format(python=sys.executable))
        os.chmod(fake, os.stat(fake).st_mode | stat.S_IXUSR)
        self.configure()
        self.environ = {
            'HOME': self.tmp, 'USER': 'tester', 'LANG': 'C', 'PATH': os.environ['PATH'],
            'ANTHROPIC_API_KEY': 'k1', 'ANTHROPIC_AUTH_TOKEN': 'k2', 'OPENAI_API_KEY': 'k3',
            'CLAUDE_CODE_USE_BEDROCK': '1', 'GH_TOKEN': 'k4', 'SOME_VENDOR_API_KEY': 'k5',
        }
        self.workdirs = []

    def configure(self, version='2.1.345 (Claude Code)', help_exit=0, eval_exit=0, eval_sleep=0):
        _write(os.path.join(self.bin, 'fake.json'), json.dumps({
            'log': self.log, 'version': version, 'help_exit': help_exit,
            'eval_exit': eval_exit, 'eval_sleep': eval_sleep, 'fixture': FIXTURE}))

    def factory(self):
        path = tempfile.mkdtemp(prefix='work-', dir=self.tmp)
        self.workdirs.append(path)
        return path

    def run_eval(self, skills=('agent-debug',)):
        return plugin_eval.run(list(skills), self.catalog, 'pinned-model-1', self.bin,
                               workdir_factory=self.factory, timeout=60, environ=self.environ)

    def calls(self, kind=None):
        if not os.path.exists(self.log):
            return []
        with open(self.log, encoding='utf-8') as handle:
            calls = [json.loads(line) for line in handle]
        return [c for c in calls if kind is None or c['kind'] == kind]

    # -- version gate -----------------------------------------------------

    def test_version_2_1_268_is_unavailable_and_runs_nothing(self):
        self.configure(version='2.1.268 (Claude Code)')
        out = self.run_eval()
        self.assertFalse(out['available'])
        self.assertEqual(out['notes'], ['plugin-eval: unavailable (2.1.268)'])
        self.assertEqual(out['skills'], {})
        self.assertEqual(self.calls('eval'), [])
        self.assertEqual(self.calls('help'), [])

    def test_version_2_1_269_is_available_and_runs(self):
        self.configure(version='2.1.269 (Claude Code)')
        out = self.run_eval()
        self.assertTrue(out['available'])
        self.assertEqual(out['notes'], [])
        self.assertEqual(len(self.calls('eval')), 1)
        self.assertIn('agent-debug/e1', out['skills']['agent-debug']['cases'])

    def test_version_compare_is_numeric(self):
        self.assertTrue(plugin_eval.version_ok('2.1.1000'))
        self.assertTrue(plugin_eval.version_ok('2.2.0'))
        self.assertFalse(plugin_eval.version_ok('2.1.99'))
        self.assertFalse(plugin_eval.version_ok('garbage'))
        self.assertFalse(plugin_eval.version_ok(None))

    def test_missing_subcommand_is_recorded_once_and_not_fatal(self):
        self.configure(help_exit=1)
        out = self.run_eval(skills=('agent-debug', 'beta'))
        self.assertFalse(out['available'])
        self.assertEqual(out['notes'], ['plugin-eval: unavailable (2.1.345)'])
        self.assertEqual(out['errors'], {})
        self.assertEqual(len(self.calls('help')), 1)
        self.assertEqual(self.calls('eval'), [])

    def test_claude_not_on_path_is_unavailable(self):
        out = plugin_eval.run(['agent-debug'], self.catalog, 'm', os.path.join(self.tmp, 'empty'),
                              workdir_factory=self.factory, environ=self.environ)
        self.assertEqual(out['notes'], ['plugin-eval: unavailable (unknown)'])

    def test_failed_eval_is_an_error_for_that_skill_not_a_raise(self):
        self.configure(eval_exit=2)
        out = self.run_eval()
        self.assertIn('exited 2', out['errors']['agent-debug'])
        self.assertEqual(out['skills'], {})
        self.assertEqual(out['sessions'], 6)  # a failed run still counts against the cap
        for path in self.workdirs:
            self.assertFalse(os.path.exists(path))

    def test_timeout_kills_the_process_group_and_is_not_fatal(self):
        self.configure(eval_sleep=30)
        out = plugin_eval.run(['agent-debug'], self.catalog, 'm', self.bin,
                              workdir_factory=self.factory, timeout=2, environ=self.environ)
        self.assertIn('timed out', out['errors']['agent-debug'])
        self.assertEqual(out['sessions'], 6)
        with open(self.log + '.child') as handle:
            pid = int(handle.read())
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except OSError:
                break
            time.sleep(0.1)
        else:
            self.fail('a child of the plugin eval outlived the timeout')
        for path in self.workdirs:
            self.assertFalse(os.path.exists(path))

    def test_unexpected_error_is_recorded_not_raised(self):
        def broken():
            raise OSError('no temp folder')
        out = plugin_eval.run(['agent-debug'], self.catalog, 'm', self.bin,
                              workdir_factory=broken, environ=self.environ)
        self.assertIn('OSError', out['errors']['agent-debug'])

    def test_sessions_are_counted_for_the_daily_cap(self):
        out = self.run_eval()
        self.assertEqual(out['skills']['agent-debug']['sessions'], 3 * 1 * 2)
        self.assertEqual(out['sessions'], 6)

    # -- the generated plugin ----------------------------------------------

    def test_plugin_holds_only_delivered_skills(self):
        self.run_eval(skills=('agent-debug', 'zz-canary'))
        calls = self.calls('eval')
        self.assertEqual(len(calls), 1)  # the canary is never run as a plugin case
        files = calls[0]['files']
        skill_files = sorted(f for f in files if f.startswith('skills/'))
        self.assertEqual(skill_files, ['skills/agent-debug/SKILL.md', 'skills/agent-debug/references/notes.md',
                                       'skills/beta/SKILL.md'])
        self.assertIn('.claude-plugin/plugin.json', files)
        for f in files:
            self.assertNotIn('.held', f)
            self.assertNotIn('zz-canary', f)
            self.assertNotIn('sdd-held', f)
            self.assertFalse(f.endswith('evals.json'))
            self.assertNotIn('looping-agent', f)

    def test_cases_and_graders(self):
        self.run_eval()
        call = self.calls('eval')[0]
        texts = call['texts']
        self.assertEqual(sorted(texts), [
            'evals/agent-debug--e1/graders/expect-1.md', 'evals/agent-debug--e1/graders/expect-2.md',
            'evals/agent-debug--e1/prompt.md',
            'evals/agent-debug--n1/graders/fired.md', 'evals/agent-debug--n1/prompt.md',
            'evals/agent-debug--p1/graders/fired.md', 'evals/agent-debug--p1/prompt.md'])
        self.assertIn('type: tool_used\ntool: Skill', texts['evals/agent-debug--p1/graders/fired.md'])
        self.assertIn('type: llm', texts['evals/agent-debug--e1/graders/expect-1.md'])
        self.assertIn('Names the schema check', texts['evals/agent-debug--e1/graders/expect-1.md'])
        prompt = texts['evals/agent-debug--p1/prompt.md']
        self.assertIn('allowed_tools: [Read, Glob, Grep, Skill]', prompt)
        self.assertIn('runs: 1', prompt)
        self.assertTrue(prompt.rstrip().endswith('My agent loops on one tool.'))

    def test_fixture_case_is_skipped_with_reason(self):
        out = self.run_eval()
        skipped = out['skills']['agent-debug']['skipped']
        self.assertEqual(list(skipped), ['agent-debug/e2'])
        self.assertIn('scaffold_script', skipped['agent-debug/e2'])

    # -- sandbox -----------------------------------------------------------

    def test_api_keys_are_absent_from_the_child_environment(self):
        self.run_eval()
        calls = self.calls()
        self.assertTrue(calls)
        for call in calls:
            env = call['env']
            for key in env:
                self.assertFalse(execute.is_api_key_var(key), key)
            for key in ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'OPENAI_API_KEY', 'GH_TOKEN',
                        'CLAUDE_CODE_USE_BEDROCK', 'SOME_VENDOR_API_KEY'):
                self.assertNotIn(key, env)
            self.assertEqual(env['PATH'], self.bin)

    def test_command_pins_model_and_stays_local(self):
        self.run_eval()
        call = self.calls('eval')[0]
        argv = call['argv']
        self.assertEqual(argv[argv.index('--model') + 1], 'pinned-model-1')
        self.assertEqual(argv[argv.index('--judge-model') + 1], 'pinned-model-1')
        self.assertEqual(argv[argv.index('--ablation') + 1], 'with-without')
        self.assertEqual(argv[argv.index('--runs') + 1], '1')
        for flag in ('--no-publish', '--trust-plugin', '--disallow-tools', 'WebFetch', 'WebSearch'):
            self.assertIn(flag, argv)
        for flag in ('--scaffold', '--allow-tools', '--allow-real-servers'):
            self.assertNotIn(flag, argv)
        cwd = os.path.realpath(call['cwd'])
        self.assertTrue(cwd.startswith(os.path.realpath(self.tmp)))
        self.assertFalse(cwd.startswith(os.path.realpath(_ROOT) + os.sep))
        self.assertFalse(os.path.realpath(argv[2]).startswith(os.path.realpath(self.catalog)))
        for path in self.workdirs:
            self.assertFalse(os.path.exists(path))

    def test_workdir_inside_the_catalog_is_refused(self):
        inside = os.path.join(self.catalog, 'work')
        os.makedirs(inside)
        out = plugin_eval.run(['agent-debug'], self.catalog, 'm', self.bin,
                              workdir_factory=lambda: inside, environ=self.environ)
        self.assertIn('apart from the catalog', out['errors']['agent-debug'])
        self.assertTrue(os.path.isdir(inside))

    # -- result parsing and state ------------------------------------------

    def test_delta_is_parsed_from_the_recorded_fixture(self):
        with open(FIXTURE, encoding='utf-8') as handle:
            result = json.load(handle)
        records = plugin_eval.parse_result(result, 'agent-debug', '2.1.300', 'pinned-model-1')
        self.assertEqual(sorted(records), ['agent-debug/e1', 'agent-debug/p1'])  # other-skill left out
        self.assertEqual(records['agent-debug/e1'], {
            'with': 0.75, 'without': 0.25, 'delta': 0.5, 'fired': None,
            'cli_version': '2.1.345', 'model': 'pinned-model-1'})
        p1 = records['agent-debug/p1']
        self.assertEqual((p1['with'], p1['without'], p1['delta'], p1['fired']), (1.0, 0.0, 1.0, 1.0))

    def test_unknown_result_schema_is_refused(self):
        with self.assertRaises(plugin_eval.PluginEvalError):
            plugin_eval.parse_result({'schemaVersion': 2, 'cases': []}, 'agent-debug', 'v', 'm')

    def test_non_numeric_scores_are_none(self):
        result = {'schemaVersion': 1, 'cases': [
            {'name': 'agent-debug--p1', 'aggregates': {'score': None, 'scoreWithout': True, 'delta': 'x'}}]}
        record = plugin_eval.parse_result(result, 'agent-debug', '2.1.300', 'm')['agent-debug/p1']
        self.assertEqual((record['with'], record['without'], record['delta']), (None, None, None))
        self.assertEqual(record['cli_version'], '2.1.300')

    def test_store_and_evidence_for_a_regression_issue(self):
        out = self.run_eval()
        state = {'evals': {'skills': {}}}
        plugin_eval.store(state, out, '2026-12-18T00:00:00Z')
        self.assertIn('skills', state['evals'])
        lines = plugin_eval.evidence(state, 'agent-debug')
        self.assertIn('Claude Code 2.1.345', lines[0])
        self.assertIn('- agent-debug/e1: with 0.75, without 0.25, delta +0.50', lines)
        self.assertEqual(plugin_eval.evidence(state, 'beta'), [])
        self.assertEqual(plugin_eval.evidence({}, 'agent-debug'), [])
        for line in lines:
            self.assertNotIn('\u2014', line)
            self.assertNotIn('\u2013', line)

    def test_unavailable_run_stores_nothing(self):
        self.configure(version='2.1.268')
        state = {}
        plugin_eval.store(state, self.run_eval(), 'now')
        self.assertEqual(state['evals'][plugin_eval.STATE_KEY], {})


    def test_planned_sessions_match_what_build_plugin_writes(self):
        built = plugin_eval.build_plugin(os.path.join(self.tmp, 'plugin'), self.catalog, 'agent-debug', runs=2)
        self.assertEqual(plugin_eval.planned_sessions(self.catalog, 'agent-debug', runs=2),
                         len(built['cases']) * 2 * 2)
        self.assertEqual(plugin_eval.planned_sessions(self.catalog, 'agent-debug'), 3 * plugin_eval.DEFAULT_RUNS * 2)

    def test_planned_sessions_writes_nothing(self):
        before = sorted(os.listdir(self.tmp))
        plugin_eval.planned_sessions(self.catalog, 'agent-debug')
        self.assertEqual(sorted(os.listdir(self.tmp)), before)


if __name__ == '__main__':
    unittest.main()
