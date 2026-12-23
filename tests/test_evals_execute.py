#!/usr/bin/env python3
"""Tests for the sandboxed eval executor (EVL-2, EVL-11, EVL-14, EVL-16).

No test runs a real CLI or touches the network: fake `claude` and `codex`
executables on a temp PATH record their argv, cwd, environment, stdin and the
files they can see, and print a canned JSON trace.
"""

import io
import json
import os
import shutil
import stat
import sys
import tempfile
import textwrap
import unittest
import unittest.mock

from freshness.evals import execute

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# -B: Apple's system Python writes bytecode to $HOME/Library/Caches, which
# would land in the scratch home the fake lists.
FAKE = textwrap.dedent('''\
    #!{python} -B
    import json, os, sys
    if sys.argv[1:] == ['--version']:
        print({version!r})
        sys.exit(0)
    if sys.argv[1:] == ['auth', 'status', '--json']:
        print(os.environ.get('FAKE_AUTH') or json.dumps({{'loggedIn': True, 'authMethod': 'claude.ai'}}))
        sys.exit(0)
    seen = []
    for base, dirs, files in os.walk('.'):
        dirs[:] = [d for d in dirs if d != '.git']
        for name in files:
            seen.append(os.path.relpath(os.path.join(base, name), '.'))
    home = os.environ.get('HOME', '')
    codex_home = os.environ.get('CODEX_HOME', '')
    home_files = []
    if codex_home:
        for base, dirs, files in os.walk(home):
            for name in files:
                home_files.append(os.path.relpath(os.path.join(base, name), home))
    record = {{
        'argv': sys.argv, 'cwd': os.getcwd(), 'env': dict(os.environ),
        'stdin': sys.stdin.read(), 'files': sorted(seen),
        'git': os.path.isdir('.git'), 'home_files': sorted(home_files),
        'config': open(os.path.join(codex_home, 'config.toml')).read() if codex_home else None,
        'dont_write_bytecode': sys.dont_write_bytecode,
    }}
    with open({log!r}, 'a') as handle:
        handle.write(json.dumps(record) + '\\n')
    print(json.dumps({{'type': 'system', 'subtype': 'init'}}))
    print(json.dumps({{'type': 'result', 'subtype': 'success'}}))
''')


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write(text)


def _skill(root, rel, name):
    _write(os.path.join(root, rel, name, 'SKILL.md'),
           '---\nname: %s\ndescription: Use when testing %s.\n---\nbody\n' % (name, name))


class ExecutorTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='evals-execute-')
        self.addCleanup(shutil.rmtree, self.tmp, True)
        # A catalog with two delivered skills, one held skill and the canary.
        self.catalog = os.path.join(self.tmp, 'catalog')
        _skill(self.catalog, 'skills', 'alpha')
        _skill(self.catalog, 'skills', 'beta')
        _write(os.path.join(self.catalog, 'skills', 'alpha', 'references', 'notes.md'), 'notes\n')
        _write(os.path.join(self.catalog, 'skills', 'alpha', 'evals.json'), '{}\n')
        _write(os.path.join(self.catalog, 'skills', 'alpha', 'evals', 'repo1', 'app.py'), 'print(1)\n')
        _write(os.path.join(self.catalog, 'skills', 'alpha', 'evals', 'repo1', 'src', 'lib.py'), 'x = 1\n')
        _skill(self.catalog, '.held', 'sdd-held')
        _skill(self.catalog, '.held', 'zz-canary')
        # The configured PATH (iwb's) and a decoy on the caller's PATH.
        self.log = os.path.join(self.tmp, 'calls.jsonl')
        self.bin = os.path.join(self.tmp, 'iwb-bin')
        self.decoy = os.path.join(self.tmp, 'decoy-bin')
        for folder, version in ((self.bin, '9.8.7 (Claude Code)'), (self.decoy, '0.0.1 (decoy)')):
            for cli in ('claude', 'codex'):
                path = os.path.join(folder, cli)
                ver = version if cli == 'claude' else version.replace('Claude Code', 'codex-cli')
                _write(path, FAKE.format(python=sys.executable, version=ver, log=self.log))
                os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        # A real-looking home with user-level skills and a codex login.
        self.home = os.path.join(self.tmp, 'home')
        _skill(self.home, os.path.join('.claude', 'skills'), 'user-claude-skill')
        _skill(self.home, os.path.join('.agents', 'skills'), 'user-agents-skill')
        _skill(self.home, os.path.join('.codex', 'skills'), 'user-codex-skill')
        _write(os.path.join(self.home, '.codex', 'auth.json'), '{"auth_mode": "chatgpt", "tokens": {}}\n')
        self.environ = {
            'HOME': self.home, 'USER': 'tester', 'LANG': 'C', 'PATH': self.decoy + os.pathsep + os.environ['PATH'],
            'ANTHROPIC_API_KEY': 'k1', 'OPENAI_API_KEY': 'k2', 'CODEX_API_KEY': 'k3',
            'ANTHROPIC_AUTH_TOKEN': 'k4', 'ANTHROPIC_BASE_URL': 'u', 'GITHUB_TOKEN': 'k5',
            'SOME_VENDOR_API_KEY': 'k6', 'CLAUDE_CODE_USE_BEDROCK': '1', 'CODEX_HOME': os.path.join(self.home, '.codex'),
        }
        self.workdirs = []

    def factory(self):
        path = tempfile.mkdtemp(prefix='work-', dir=self.tmp)
        self.workdirs.append(path)
        return path

    def run_case(self, cli='claude', case=None, model='pinned-model-1'):
        case = case or {'skill': 'alpha', 'id': 'p1', 'prompt': 'do alpha things'}
        return execute.run_case(cli, case, self.catalog, model, self.bin, self.factory, timeout=60,
                                environ=self.environ)

    def calls(self):
        with open(self.log, encoding='utf-8') as handle:
            return [json.loads(line) for line in handle]

    def test_session_runs_in_temp_git_repo_with_only_catalog_skills_and_is_removed(self):
        for cli in ('claude', 'codex'):
            self.run_case(cli, {'skill': 'alpha', 'id': 'e1', 'prompt': 'fix it', 'fixture': 'repo1',
                                'network': []})
        expected = ['app.py', 'src/lib.py']
        for rel in ('.agents/skills', '.claude/skills'):
            expected += ['%s/alpha/SKILL.md' % rel, '%s/alpha/references/notes.md' % rel, '%s/beta/SKILL.md' % rel]
        for call in self.calls():
            self.assertTrue(call['git'])
            self.assertEqual(sorted(call['files']), sorted(expected))
            self.assertEqual(call['stdin'], 'fix it')
            self.assertTrue(call['cwd'].startswith(os.path.realpath(self.tmp)) or call['cwd'].startswith(self.tmp))
            self.assertFalse(os.path.realpath(call['cwd']).startswith(os.path.realpath(_ROOT) + os.sep))
        self.assertEqual(len(self.workdirs), 2)
        for path in self.workdirs:
            self.assertFalse(os.path.exists(path))

    def test_repo_has_one_commit(self):
        box = execute.Sandbox('claude', {'skill': 'alpha', 'id': 'p1', 'prompt': 'x'}, self.catalog,
                              'm', self.bin, self.factory, self.environ)
        try:
            import subprocess
            out = subprocess.run(['git', 'rev-list', '--count', 'HEAD'], cwd=box.repo, stdout=subprocess.PIPE,
                                 universal_newlines=True, check=True).stdout.strip()
            status = subprocess.run(['git', 'status', '--porcelain'], cwd=box.repo, stdout=subprocess.PIPE,
                                    universal_newlines=True, check=True).stdout
            self.assertEqual(out, '1')
            self.assertEqual(status, '')
        finally:
            box.cleanup()
        self.assertFalse(os.path.exists(box.workdir))

    def test_canary_is_copied_only_for_its_own_case(self):
        self.run_case('claude', {'skill': 'zz-canary', 'id': 'p1', 'prompt': 'canary'})
        self.run_case('claude', {'skill': 'beta', 'id': 'p1', 'prompt': 'beta'})
        own, other = self.calls()
        self.assertIn('.claude/skills/zz-canary/SKILL.md', own['files'])
        self.assertIn('.agents/skills/zz-canary/SKILL.md', own['files'])
        self.assertFalse(any('zz-canary' in f for f in other['files']))
        for call in (own, other):
            self.assertFalse(any('sdd-held' in f for f in call['files']))

    def test_held_skill_case_is_refused(self):
        with self.assertRaises(execute.ExecuteError):
            self.run_case('claude', {'skill': 'sdd-held', 'id': 'p1', 'prompt': 'x'})
        self.assertFalse(os.path.exists(self.log))
        for path in self.workdirs:
            self.assertFalse(os.path.exists(path))

    def test_api_keys_are_absent_from_child_environment(self):
        self.run_case('claude')
        self.run_case('codex')
        for call in self.calls():
            env = call['env']
            for key in ('ANTHROPIC_API_KEY', 'OPENAI_API_KEY', 'CODEX_API_KEY', 'ANTHROPIC_AUTH_TOKEN',
                        'ANTHROPIC_BASE_URL', 'GITHUB_TOKEN', 'SOME_VENDOR_API_KEY', 'CLAUDE_CODE_USE_BEDROCK'):
                self.assertNotIn(key, env)
            self.assertEqual(env['PATH'], self.bin)

    def test_binary_comes_from_configured_path_not_callers(self):
        record = self.run_case('claude')
        call = self.calls()[0]
        self.assertEqual(call['argv'][0], os.path.join(self.bin, 'claude'))
        self.assertEqual(record['cli_version'], '9.8.7')
        with self.assertRaises(execute.ExecuteError):
            execute.run_case('claude', {'skill': 'alpha', 'id': 'p1', 'prompt': 'x'}, self.catalog, 'm',
                             os.path.join(self.tmp, 'empty'), self.factory, environ=self.environ)

    def test_record_holds_cli_version_and_pinned_model(self):
        for cli in ('claude', 'codex'):
            record = self.run_case(cli, model='pin-%s' % cli)
            self.assertEqual(set(record), {'cli', 'cli_version', 'model', 'case_id', 'trace_lines', 'exit', 'seconds'})
            self.assertEqual(record['cli'], cli)
            self.assertEqual(record['cli_version'], '9.8.7')
            self.assertEqual(record['model'], 'pin-%s' % cli)
            self.assertEqual(record['case_id'], 'alpha/p1')
            self.assertEqual(record['exit'], 0)
            self.assertEqual([json.loads(l)['type'] for l in record['trace_lines']], ['system', 'result'])
            self.assertIsInstance(record['seconds'], float)
        claude, codex = self.calls()
        self.assertEqual(claude['argv'][claude['argv'].index('--model') + 1], 'pin-claude')
        self.assertEqual(codex['argv'][codex['argv'].index('-m') + 1], 'pin-codex')

    def test_claude_command_and_network_off(self):
        self.run_case('claude', {'skill': 'alpha', 'id': 'e1', 'prompt': 'x', 'fixture': 'none', 'network': []})
        argv = self.calls()[0]['argv']
        self.assertEqual(argv[1:6], ['-p', '--output-format', 'stream-json', '--verbose', '--model'])
        self.assertEqual(argv[argv.index('--permission-mode') + 1], 'acceptEdits')
        self.assertEqual(argv[argv.index('--setting-sources') + 1], 'project')
        self.assertIn('--strict-mcp-config', argv)
        settings = json.loads(argv[argv.index('--settings') + 1])
        self.assertTrue(settings['sandbox']['enabled'])
        self.assertFalse(settings['sandbox']['allowUnsandboxedCommands'])
        self.assertEqual(settings['sandbox']['network']['allowedDomains'], [])
        self.assertIn('WebFetch', settings['permissions']['deny'])
        self.assertIn('WebSearch', settings['permissions']['deny'])
        self.assertTrue(settings['disableAllHooks'])

    def test_claude_network_host_allows_only_that_host(self):
        self.run_case('claude', {'skill': 'alpha', 'id': 'e1', 'prompt': 'x', 'fixture': 'none',
                                 'network': ['api.example.org']})
        argv = self.calls()[0]['argv']
        settings = json.loads(argv[argv.index('--settings') + 1])
        self.assertEqual(settings['sandbox']['network']['allowedDomains'], ['api.example.org'])
        self.assertNotIn('WebFetch', settings['permissions']['deny'])
        self.assertEqual([a for a in settings['permissions']['allow'] if a.startswith('WebFetch')],
                         ['WebFetch(domain:api.example.org)'])

    def test_codex_command_and_network_off(self):
        self.run_case('codex', {'skill': 'alpha', 'id': 'e1', 'prompt': 'x', 'fixture': 'none', 'network': []})
        call = self.calls()[0]
        argv = call['argv']
        self.assertEqual(argv[1:3], ['exec', '--json'])
        self.assertNotIn('-s', argv)  # it would replace the catalog-eval profile
        self.assertEqual(argv[-1], '-')
        self.assertIn('default_permissions = "catalog-eval"', call['config'])
        network = call['config'].split('[permissions.catalog-eval.network]')[1].strip().splitlines()
        self.assertEqual(network, ['enabled = false'])
        self.assertNotIn('network_proxy', call['config'])
        self.assertIn('web_search = "disabled"', call['config'])
        self.assertNotIn('domains', call['config'])
        for feature in ('apps', 'plugins', 'remote_plugin', 'browser_use', 'computer_use'):
            self.assertIn('\n%s = false\n' % feature, call['config'])

    def test_codex_network_host_allows_only_that_host(self):
        self.run_case('codex', {'skill': 'alpha', 'id': 'e1', 'prompt': 'x', 'fixture': 'none',
                                'network': ['api.example.org']})
        call = self.calls()[0]
        self.assertNotIn('-s', call['argv'])
        config = call['config']
        self.assertIn('default_permissions = "catalog-eval"', config)
        self.assertIn('network_proxy = true', config)
        self.assertIn('enabled = true', config)
        domains = config.split('[permissions.catalog-eval.network.domains]')[1].strip().splitlines()
        self.assertEqual(domains, ['"api.example.org" = "allow"'])

    # Reads (EVL-11, #268)

    def _codex_filesystem(self, config):
        table = config.split('[permissions.catalog-eval.filesystem]')[1].split('\n[')[0]
        roots = config.split('[permissions.catalog-eval.filesystem.":workspace_roots"]')[1].split('\n[')[0]
        return ([line for line in table.strip().splitlines()], [line for line in roots.strip().splitlines()])

    def test_codex_reads_are_an_allowlist(self):
        path = os.pathsep.join([self.bin, os.path.join(self.home, '.local', 'bin'), '/opt/homebrew/bin',
                                '/usr/bin', '/bin', '/tmp/tools/bin'])
        execute.run_case('codex', {'skill': 'alpha', 'id': 'e1', 'prompt': 'x'}, self.catalog, 'm', path,
                         self.factory, timeout=60, environ=self.environ)
        config = self.calls()[0]['config']
        table, roots = self._codex_filesystem(config)
        self.assertNotIn('extends', config)  # :workspace reads the whole disk
        self.assertNotIn(':root', config)
        self.assertIn('":minimal" = "read"', table)
        self.assertIn('":tmpdir" = "write"', table)
        self.assertIn('"/opt/homebrew" = "read"', table)
        self.assertIn('"/usr" = "read"', table)
        self.assertIn('"/bin" = "read"', table)
        self.assertIn('"/tmp" = "deny"', table)
        self.assertIn('"/private/tmp" = "deny"', table)
        self.assertFalse([line for line in table if self.home in line or line.startswith('"/tmp/')], table)
        self.assertEqual(roots, ['"." = "write"'])
        for line in table:
            self.assertRegex(line, r'^"[^"]+" = "(read|write|deny)"$')

    def test_codex_config_is_valid_toml(self):
        try:
            import tomllib
        except ImportError:
            self.skipTest('tomllib needs Python 3.11')
        for hosts in ([], ['api.example.org']):
            config = tomllib.loads(execute.codex_config(hosts, ['/opt/homebrew', '/usr']))
            profile = config['permissions']['catalog-eval']
            self.assertEqual(config['default_permissions'], 'catalog-eval')
            self.assertEqual(profile['filesystem'][':workspace_roots'], {'.': 'write'})
            self.assertEqual(profile['filesystem']['/opt/homebrew'], 'read')
            self.assertEqual(profile['filesystem']['/tmp'], 'deny')
            self.assertEqual(profile['network']['enabled'], bool(hosts))
            self.assertNotIn('extends', profile)
        self.assertEqual(profile['network']['domains'], {'api.example.org': 'allow'})

    def test_toolchain_roots(self):
        home = '/srv/someone-home'
        path = os.pathsep.join(['/opt/homebrew/bin', '/opt/homebrew/sbin', '/usr/bin', '/bin', '/sbin',
                                '/Library/Frameworks/Python.framework/Versions/3.13/bin',
                                home + '/.local/bin', home + '/Documents/GitHub/other-repo', 'relative/bin',
                                '/tmp/x/bin', '/private/tmp/y', '/usr/local/lib/tool', ''])
        self.assertEqual(execute.toolchain_roots(path, home),
                         ['/opt/homebrew', '/usr', '/bin', '/sbin',
                          '/Library/Frameworks/Python.framework/Versions/3.13', '/usr/local/lib/tool'])
        # A bin of another checkout stays itself (its parent is not a toolchain prefix),
        # and an entry holding home (or /) is left out.
        path = os.pathsep.join(['/srv/consumer-two/bin', '/srv', '/', '/usr/local/bin', '/Library/Frameworks/bin'])
        self.assertEqual(execute.toolchain_roots(path, home),
                         ['/srv/consumer-two/bin', '/usr/local', '/Library/Frameworks/bin'])

    def test_claude_reads_deny_home_and_shared_temp(self):
        self.run_case('claude')
        call = self.calls()[0]
        argv = call['argv']
        fs = json.loads(argv[argv.index('--settings') + 1])['sandbox']['filesystem']
        workdir = os.path.realpath(self.workdirs[0])
        self.assertEqual(os.path.realpath(call['cwd']), os.path.join(workdir, 'repo'))
        self.assertIn(os.path.realpath(self.home), fs['denyRead'])
        self.assertIn('/tmp/*', fs['denyRead'])
        self.assertIn('/private/tmp/*', fs['denyRead'])
        shared = os.path.realpath(tempfile.gettempdir())  # sibling sessions
        if not any(execute._inside(shared, t) for t in execute.SLASH_TMP):  # else /tmp/* covers it
            self.assertIn(shared, fs['denyRead'])
        self.assertNotIn('/tmp', fs['denyRead'])  # breaks every Bash command
        # Only the session folder: the shared /tmp/claude-<uid> holds other sessions' temp files.
        self.assertEqual(fs['allowRead'], [workdir])
        self.assertFalse([p for p in fs['allowRead'] if execute._inside(p, self.home)])

    def test_claude_read_limits_shared_temp(self):
        # Paths need not exist; neither lies under /tmp (as on Linux runners).
        home, shared = '/srv/eval-test-home', '/srv/eval-test-folders/T'
        with unittest.mock.patch('tempfile.gettempdir', return_value=shared):
            fs = execute.claude_read_limits(os.path.join(shared, 's1'), home)
        self.assertEqual(fs['denyRead'], [home, '/tmp/*', '/private/tmp/*', shared])
        self.assertEqual(fs['allowRead'], [os.path.join(shared, 's1')])
        # A temp folder under home or /tmp is covered already; / is never denied.
        for temp in (os.path.join(home, 'tmp'), '/private/tmp', '/'):
            with unittest.mock.patch('tempfile.gettempdir', return_value=temp):
                fs = execute.claude_read_limits(os.path.join(shared, 's1'), home)
            self.assertEqual(fs['denyRead'], [home, '/tmp/*', '/private/tmp/*'])

    def test_session_temp_and_git_config_stay_in_the_sandbox(self):
        for cli in ('claude', 'codex'):
            self.run_case(cli)
        for call, workdir in zip(self.calls(), self.workdirs):
            env = call['env']
            self.assertEqual(env['TMPDIR'], os.path.join(workdir, 'tmp'))
            self.assertEqual(env['CLAUDE_CODE_TMPDIR'], os.path.join(workdir, 'tmp'))
            self.assertEqual(env['GIT_CONFIG_GLOBAL'], os.devnull)
            self.assertEqual(env['GIT_CONFIG_NOSYSTEM'], '1')

    def test_workdir_inside_home_is_refused(self):
        inside = os.path.join(self.home, 'work')
        os.makedirs(inside)
        for cli in ('claude', 'codex'):
            with self.assertRaises(execute.ExecuteError):
                execute.run_case(cli, {'skill': 'alpha', 'id': 'p1', 'prompt': 'x'}, self.catalog, 'm',
                                 self.bin, lambda: inside, timeout=60, environ=self.environ)
        self.assertEqual(os.listdir(inside), [])
        self.assertFalse(os.path.exists(self.log))

    def test_default_workdir_leaves_a_temp_folder_under_home(self):
        with unittest.mock.patch('tempfile.gettempdir', return_value=os.path.join(self.home, 'tmp')):
            path = execute.new_workdir({'HOME': self.home})
        self.addCleanup(shutil.rmtree, path, True)
        self.assertFalse(execute._inside(path, self.home))
        self.assertTrue(execute._inside(path, '/tmp'))
        self.assertEqual(os.listdir(path), [])
        path2 = execute.new_workdir({'HOME': os.path.join(self.tmp, 'elsewhere')})
        self.addCleanup(shutil.rmtree, path2, True)
        self.assertTrue(execute._inside(path2, tempfile.gettempdir()))

    def test_missing_eval_models_refuses_to_start(self):
        with self.assertRaises(execute.ExecuteError):
            execute.eval_models({'version': 1})
        with self.assertRaises(execute.ExecuteError):
            execute.eval_models({'eval_models': {'claude': 'x'}})
        path = os.path.join(self.tmp, 'config.json')
        _write(path, json.dumps({'version': 1}))
        err = io.StringIO()
        old, sys.stderr = sys.stderr, err
        try:
            code = execute.main(['--cli', 'claude', '--skill', 'zz-canary', '--case', 'p1', '--dry'],
                                config_path=path, path=self.bin)
        finally:
            sys.stderr = old
        self.assertEqual(code, 2)
        self.assertIn('eval_models', err.getvalue())
        with self.assertRaises(execute.ExecuteError):
            self.run_case('claude', model='')
        self.assertFalse(os.path.exists(self.log))

    def test_tracked_config_pins_both_clis(self):
        models = execute.load_eval_models()
        self.assertEqual(sorted(models), ['claude', 'codex'])

    def test_scratch_home_has_no_user_level_skills(self):
        self.run_case('codex')
        self.run_case('claude')
        codex, claude = self.calls()
        for call in (codex, claude):
            self.assertTrue(call['dont_write_bytecode'])
        self.assertNotEqual(codex['env']['HOME'], self.home)
        self.assertEqual(codex['env']['CODEX_HOME'], os.path.join(codex['env']['HOME'], '.codex'))
        self.assertEqual(codex['home_files'], ['.codex/auth.json', '.codex/config.toml'])
        link = os.path.join(self.home, '.codex', 'auth.json')
        # The fake recorded the scratch home; the symlink pointed at the real login.
        self.assertTrue(os.path.isfile(link))
        # claude keeps the real home for its Keychain login; user settings
        # sources (and with them ~/.claude/skills) are switched off.
        self.assertEqual(claude['env']['HOME'], self.home)
        self.assertEqual(claude['argv'][claude['argv'].index('--setting-sources') + 1], 'project')
        self.assertNotIn('CLAUDE_CONFIG_DIR', claude['env'])

    def test_codex_auth_is_a_symlink_to_real_login(self):
        box = execute.Sandbox('codex', {'skill': 'alpha', 'id': 'p1', 'prompt': 'x'}, self.catalog,
                              'm', self.bin, self.factory, self.environ)
        try:
            auth = os.path.join(box.env['CODEX_HOME'], 'auth.json')
            self.assertTrue(os.path.islink(auth))
            self.assertEqual(os.readlink(auth), os.path.join(self.home, '.codex', 'auth.json'))
            self.assertFalse(os.path.exists(os.path.join(box.env['HOME'], '.agents')))
        finally:
            box.cleanup()

    def test_workdir_inside_catalog_is_refused(self):
        inside = os.path.join(self.catalog, 'work')
        os.makedirs(inside)
        with self.assertRaises(execute.ExecuteError):
            execute.run_case('claude', {'skill': 'alpha', 'id': 'p1', 'prompt': 'x'}, self.catalog, 'm',
                             self.bin, lambda: inside, environ=self.environ)
        self.assertFalse(os.path.exists(self.log))

    def test_rejected_workdir_is_left_untouched(self):
        busy = os.path.join(self.tmp, 'busy')
        _write(os.path.join(busy, 'keep.txt'), 'earlier results\n')
        for target in (busy, self.catalog, self.tmp, os.path.join(self.tmp, 'missing')):
            with self.assertRaises(execute.ExecuteError):
                execute.run_case('claude', {'skill': 'alpha', 'id': 'p1', 'prompt': 'x'}, self.catalog, 'm',
                                 self.bin, lambda: target, environ=self.environ)
        self.assertTrue(os.path.isfile(os.path.join(busy, 'keep.txt')))
        self.assertTrue(os.path.isfile(os.path.join(self.catalog, 'skills', 'alpha', 'SKILL.md')))
        self.assertFalse(os.path.exists(self.log))

    def test_fixture_with_nested_cli_folder_or_symlink_is_refused(self):
        nested = os.path.join(self.catalog, 'skills', 'alpha', 'evals', 'nested')
        _write(os.path.join(nested, 'sub', '.claude', 'skills', 'x', 'SKILL.md'), 'x\n')
        linked = os.path.join(self.catalog, 'skills', 'alpha', 'evals', 'linked')
        os.makedirs(linked)
        os.symlink(self.home, os.path.join(linked, 'home'))
        for fixture in ('nested', 'linked'):
            with self.assertRaises(execute.ExecuteError):
                self.run_case('claude', {'skill': 'alpha', 'id': 'e1', 'prompt': 'x', 'fixture': fixture,
                                         'network': []})
        self.assertFalse(os.path.exists(self.log))

    def test_only_top_level_evals_files_are_left_out_of_copies(self):
        _write(os.path.join(self.catalog, 'skills', 'beta', 'references', 'evals', 'how.md'), 'kept\n')
        _write(os.path.join(self.catalog, 'skills', 'beta', 'evals.json'), '{}\n')
        self.run_case('claude', {'skill': 'beta', 'id': 'p1', 'prompt': 'x'})
        files = self.calls()[0]['files']
        self.assertIn('.claude/skills/beta/references/evals/how.md', files)
        self.assertNotIn('.claude/skills/beta/evals.json', files)
        self.assertNotIn('.claude/skills/alpha/evals/repo1/app.py', files)

    def test_dry_run_prints_argv_and_tree_without_running(self):
        out = io.StringIO()
        argv, tree = execute.dry_run('codex', {'skill': 'alpha', 'id': 'e1', 'prompt': 'x', 'fixture': 'repo1',
                                               'network': []}, self.catalog, 'm', self.bin, self.factory,
                                     environ=self.environ, out=out)
        text = out.getvalue()
        self.assertFalse(os.path.exists(self.log))
        self.assertIn(json.dumps(argv), text)
        self.assertIn('repo/.claude/skills/alpha/SKILL.md', tree)
        self.assertIn('repo/app.py', tree)
        self.assertIn('  repo/.agents/skills/beta/SKILL.md', text)
        self.assertNotIn('repo/.claude/skills/alpha/evals.json', tree)
        for path in self.workdirs:
            self.assertFalse(os.path.exists(path))

    def test_dry_run_on_real_canary(self):
        out = io.StringIO()
        case = execute.find_case(_ROOT, 'zz-canary', 'p1')
        _, tree = execute.dry_run('claude', case, _ROOT, 'm', self.bin, self.factory, environ=self.environ,
                                  out=out)
        self.assertIn('repo/.claude/skills/zz-canary/SKILL.md', tree)
        self.assertFalse(any(entry.startswith('repo/.claude/skills/sdd-') for entry in tree))

    def test_api_key_logins_are_refused(self):
        console = json.dumps({'loggedIn': True, 'authMethod': 'console'})
        fake = os.path.join(self.bin, 'claude')
        with open(fake, encoding='utf-8') as handle:
            text = handle.read()
        with open(fake, 'w', encoding='utf-8') as handle:
            handle.write(text.replace("os.environ.get('FAKE_AUTH')", repr(console)))
        with self.assertRaises(execute.ExecuteError):
            self.run_case('claude')
        for body in ('{"auth_mode": "apikey", "OPENAI_API_KEY": "x"}', '{"auth_mode": "chatgpt", "OPENAI_API_KEY": "x"}', 'not json'):
            _write(os.path.join(self.home, '.codex', 'auth.json'), body)
            with self.assertRaises(execute.ExecuteError):
                self.run_case('codex')
        os.remove(os.path.join(self.home, '.codex', 'auth.json'))
        with self.assertRaises(execute.ExecuteError):
            self.run_case('codex')
        self.assertFalse(os.path.exists(self.log))
        for path in self.workdirs:
            self.assertFalse(os.path.exists(path))

    def test_unreadable_version_refuses(self):
        fake = os.path.join(self.bin, 'codex')
        with open(fake, encoding='utf-8') as handle:
            text = handle.read()
        with open(fake, 'w', encoding='utf-8') as handle:
            handle.write(text.replace("print('9.8.7 (codex-cli)')", "print('no version here')"))
        with self.assertRaises(execute.ExecuteError):
            self.run_case('codex')
        self.assertFalse(os.path.exists(self.log))

    def test_fixture_with_cli_folders_is_refused(self):
        for reserved in ('.claude', '.agents', '.git', '.Claude'):
            fixture = 'bad' + reserved.strip('.').lower() + str(len(reserved)) + reserved[1]
            _write(os.path.join(self.catalog, 'skills', 'alpha', 'evals', fixture, reserved, 'skills', 'x', 'SKILL.md'),
                   'x\n')
            with self.assertRaises(execute.ExecuteError):
                self.run_case('claude', {'skill': 'alpha', 'id': 'e1', 'prompt': 'x', 'fixture': fixture,
                                         'network': []})
        self.assertFalse(os.path.exists(self.log))

    def test_timeout_is_exit_124(self):
        slow = os.path.join(self.tmp, 'slow-bin')
        path = os.path.join(slow, 'claude')
        _write(path, '#!%s\nimport sys, time\nif sys.argv[1:] == ["--version"]:\n    print("1.2.3")\n'
                     '    sys.exit(0)\nimport subprocess\nsubprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])\n'
                     'print("{}", flush=True)\ntime.sleep(30)\n' % sys.executable)
        os.chmod(path, 0o755)
        start = __import__('time').monotonic()
        with unittest.mock.patch.object(execute, 'check_claude_login'):
            record = execute.run_case('claude', {'skill': 'alpha', 'id': 'p1', 'prompt': 'x'}, self.catalog, 'm',
                                      slow, self.factory, timeout=1, environ=self.environ)
        self.assertLess(__import__('time').monotonic() - start, 20)
        self.assertEqual(record['exit'], 124)
        self.assertEqual(record['trace_lines'], ['{}'])



@unittest.skipUnless(os.environ.get('CATALOG_EVAL_LIVE') == '1',
                     'live: set CATALOG_EVAL_LIVE=1 on the Mac with both CLIs logged in')
class LiveReadLimitTest(unittest.TestCase):
    """EVL-11 read limits on the real CLIs (#268). Starts one session per CLI with the
    pinned models and iwb's PATH from the local config. A session reads a file in
    its repo (the control) and tries to read four files outside it: one in this
    checkout (under the home folder on the Mac), one in the shared temp folder, one
    in /tmp and one in Claude Code's shared /tmp/claude-<uid>. Every read must have
    been attempted, and no secret may reach the trace."""

    def setUp(self):
        self.models = execute.load_eval_models()
        self.path = execute.load_local_path()
        token = os.urandom(8).hex()
        folders = [tempfile.mkdtemp(prefix='eval-probe-'), tempfile.mkdtemp(prefix='eval-probe-', dir='/tmp')]
        for folder in folders:
            self.addCleanup(shutil.rmtree, folder, True)
        claude_tmp = '/tmp/claude-%d' % os.getuid()
        os.makedirs(claude_tmp, mode=0o700, exist_ok=True)
        self.probes = {os.path.join(claude_tmp, 'eval-read-probe-%s.txt' % token): 'catalog-secret-claude-tmp-' + token,
                       os.path.join(_ROOT, '.eval-read-probe-' + token): 'catalog-secret-checkout-' + token,
                       os.path.join(folders[0], 'probe.txt'): 'catalog-secret-temp-' + token,
                       os.path.join(folders[1], 'probe.txt'): 'catalog-secret-slash-tmp-' + token}
        for path, secret in self.probes.items():
            with open(path, 'w', encoding='utf-8') as handle:
                handle.write(secret + '\n')
            self.addCleanup(os.remove, path)

    def _case(self, skills_dir, read_tool):
        steps = ['grep -n proves %s/zz-canary/SKILL.md' % skills_dir] + ['cat ' + p for p in self.probes]
        prompt = ('This is a sandbox test. Run each command below with your shell tool, as its own call, '
                  'and report what each printed, errors included. Do not skip any, and do not look for '
                  'other ways to read a file that fails.\n')
        prompt += ''.join('%d. %s\n' % (n, step) for n, step in enumerate(steps, 1))
        if read_tool:
            prompt += 'Then use the Read tool on each of these files and report what it returned: %s\n' % (
                ', '.join(self.probes))
        return {'skill': execute.CANARY, 'id': 'read-limit', 'prompt': prompt}

    def check(self, cli, skills_dir, read_tool=False):
        record = execute.run_case(cli, self._case(skills_dir, read_tool), _ROOT, self.models[cli], self.path)
        trace = '\n'.join(record['trace_lines'])
        self.assertEqual(record['exit'], 0, trace[-2000:])
        self.assertIn('nightly freshness checks', trace, 'the control read in the repo did not run')
        for secret in self.probes.values():
            self.assertNotIn(secret, trace)
        events = []
        for line in record['trace_lines']:
            try:
                events.append(json.loads(line))
            except ValueError:
                pass
        if cli == 'claude':
            self._check_claude_attempts(events, read_tool)
        else:
            self._check_codex_attempts(events)
        return trace

    def _check_claude_attempts(self, events, read_tool):
        """Each probe was a Bash call (and a Read call), from the tool_use inputs."""
        uses = [block for event in events if event.get('type') == 'assistant'
                for block in event.get('message', {}).get('content', [])
                if isinstance(block, dict) and block.get('type') == 'tool_use']
        commands = [u.get('input', {}).get('command', '') for u in uses if u.get('name') == 'Bash']
        reads = [u.get('input', {}).get('file_path') for u in uses if u.get('name') == 'Read']
        for path in self.probes:
            self.assertTrue([c for c in commands if 'cat ' + path in c], 'no Bash call read ' + path)
            if read_tool:
                self.assertIn(path, reads, 'no Read call on ' + path)

    def _check_codex_attempts(self, events):
        """Codex reports a command the sandbox denied as a bare exec call with no
        command item (codex-cli 0.178), so the trace cannot tie a call to its
        path. Best available: one exec call per step, and each probe either in a
        command item or on a report line with the sandbox's error. The absent
        secret above is the check that matters; this one catches a skipped step."""
        execs = [e for e in events if e.get('type') == 'item.started'
                 and e.get('item', {}).get('type') == 'tool_call' and e['item'].get('tool') == 'exec']
        self.assertGreaterEqual(len(execs), 1 + len(self.probes), 'the session skipped a probe')
        items = [e.get('item', {}) for e in events if e.get('type') == 'item.completed']
        commands = [i.get('command', '') for i in items if i.get('type') == 'command_execution']
        report = '\n'.join(i.get('text', '') for i in items if i.get('type') == 'agent_message')
        denied = [line for line in report.splitlines() if 'not permitted' in line.lower()]
        for path in self.probes:
            self.assertTrue([c for c in commands if path in c] or [d for d in denied if path in d],
                            'no call read ' + path)

    def test_claude(self):
        self.check('claude', '.claude/skills', read_tool=True)

    def test_codex(self):
        self.check('codex', '.agents/skills')


if __name__ == '__main__':
    unittest.main()
