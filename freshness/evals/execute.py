#!/usr/bin/env python3
"""Sandboxed eval executor for `claude` and `codex` (EVL-2, EVL-11, EVL-14, EVL-16).

`run_case` runs one eval case headless through one CLI and returns a run
record:

    {"cli", "cli_version", "model", "case_id", "trace_lines", "exit", "seconds"}

`trace_lines` are the CLI's JSON event lines (stdout), for the trace parser.
`exit` is the CLI's exit status (124 on timeout). `case_id` is
`<skill>/<id>`, since ids such as `p1` repeat across skills.

Sandbox (EVL-2, EVL-11, DESIGN 5 and 7.3)
-----------------------------------------

Each session gets a fresh folder from `workdir_factory` (it must be empty and
outside the catalog checkout). Inside it:

- `repo/`: a new git repository with one commit, holding the case fixture
  (the contents of `skills/<skill>/evals/<fixture>/`, if any) and a copy of
  every catalog skill under `skills/` at both `.claude/skills/<name>` and
  `.agents/skills/<name>`. Held skills (`.held/`) are never copied, except
  `zz-canary` for its own cases. Each copy leaves out `evals.json` and
  `evals/`, so the agent cannot read the expectations it is graded on.
  Nothing else is in the repository, and the session runs with it as cwd.
- `tmp/`: the session's `TMPDIR` (and Claude Code's `CLAUDE_CODE_TMPDIR`), so
  temp files stay in the sandbox.
- `home/` (codex only): the scratch home described below.

The whole folder is deleted afterwards, whatever happened. The executor
never runs in, or reads, a consumer checkout or this repository's working
tree beyond the skill folders it copies. A fixture may not hold `.git`,
`.claude`, `.agents` or `.codex`. The folder must lie outside the home
folder, which the session may not read (below).

User-level skills (checked on Claude Code 2.1.345 and codex-cli 0.178.0)
-------------------------------------------------------------------------

- claude: the subscription login lives in the macOS Keychain under the real
  home, and a scratch `HOME` or `CLAUDE_CONFIG_DIR` logs it out ("Not logged
  in"). So `HOME` stays real and `--setting-sources project` turns off the
  user (and local) setting sources, which also turns off `~/.claude/skills`,
  user plugins and user hooks; `--strict-mcp-config` with no config loads no
  MCP server. The init event then lists the repo's skills plus Claude Code's
  bundled skills, the same bundled set the bots see.
- codex: `HOME` and `CODEX_HOME` point into the scratch home, so
  `~/.agents/skills` and `$CODEX_HOME/skills` are empty. The scratch
  `CODEX_HOME` holds the executor's own `config.toml` and `auth.json` as a
  symlink to the real one. Codex 0.178 resolves an `auth.json` symlink and
  replaces its target atomically under the target's lock, so a token refresh
  during an eval lands in the real login the bots use. Codex adds its
  bundled `.system` skills, as it does for the bots.

Commands and network (EVL-11)
-----------------------------

- claude: `claude -p --output-format stream-json --verbose --model <model>
  --permission-mode acceptEdits --setting-sources project --strict-mcp-config
  --no-session-persistence --settings <json>`, prompt on stdin. acceptEdits
  accepts edits inside the repo only; any other permission request is
  denied, since print mode has nobody to ask. The settings turn on Claude
  Code's sandbox for Bash with `allowUnsandboxedCommands: false` and
  `network.allowedDomains` set to the case's hosts (empty: no network),
  disable hooks, deny `WebSearch`, and allow `WebFetch` only for the case's
  hosts (`WebFetch` is denied when there are none).
- codex: `codex exec --json --ephemeral -m <model> -`, prompt on stdin. The
  scratch `config.toml` sets `approval_policy = "never"`, `web_search =
  "disabled"`, turns off the features that reach the network outside the
  command sandbox (apps, plugins, browser and computer use, image
  generation; `CODEX_FEATURES_OFF`), and selects the permission profile
  `catalog-eval` (`default_permissions`). `-s` is left out because it would
  replace the profile. The profile's network is off, or, for a case that
  lists hosts, Codex's network proxy allowing exactly those hosts
  (`[permissions.catalog-eval.network.domains]`).

Reads (EVL-11)
--------------

A session may read the repo, its own `tmp/` and the toolchain, and nothing
else of the user's: no other checkout, no file under the home folder, no
other session's temp folder.

- codex: the `catalog-eval` profile does not extend `:workspace`, whose
  `:root = "read"` allows the whole disk. Its filesystem table is an
  allowlist: `:minimal` (the system folders a shell needs) read, the repo
  (`:workspace_roots`) and `:tmpdir` (the session's `tmp/`) write, and read
  for each toolchain root on `path` (`toolchain_roots`: each entry, or the
  folder holding a `bin` or `sbin` entry when that folder is a system or
  package-manager prefix, such as `/opt/homebrew`; an entry under the home
  folder or `/tmp`, or one holding the home folder, is left out). `/tmp` is denied outright, since
  `:minimal` would allow it; the repo's grant is more specific and wins.
- claude: the sandbox settings add `filesystem.denyRead` for the home folder,
  `/tmp/*` (and `/private/tmp/*`) and the shared temp folder
  (`tempfile.gettempdir()`, which holds the session folder), and
  `filesystem.allowRead` (which wins over `denyRead`) for the session folder
  only. The Bash sandbox's own `TMPDIR` is `$CLAUDE_CODE_TMPDIR/claude-<uid>`,
  so with `CLAUDE_CODE_TMPDIR` set to the session's `tmp/` it lies inside the
  session folder (checked on Claude Code 2.1.352: cwd tracking, heredocs and
  temp files work). The shared `/tmp/claude-<uid>`, which holds other
  sessions' temp files, stays denied. The glob denies what is inside `/tmp`
  but not `/tmp` itself. The Read, Glob and Grep tools stay in the repo
  by Claude Code's own rule: a read outside the working folder needs a
  permission prompt, and print mode has nobody to answer it.

Both CLIs get `GIT_CONFIG_GLOBAL=/dev/null` and `GIT_CONFIG_NOSYSTEM=1`, as
git in the session cannot read `~/.gitconfig`. Tools installed under the
home folder (for example `~/.local/bin` or an nvm node) cannot run inside an
eval session on either CLI. The live check is
`tests/test_evals_execute.py` `LiveReadLimitTest` (opt-in, see there).

Binaries and auth (EVL-14, EVL-16)
----------------------------------

The CLI is resolved on `path`, iwb's PATH from the Mac half's local config
(`~/.config/skills-catalog/freshness.json`, key `path`), never on the
caller's PATH, and the child's PATH is exactly `path`. The child
environment is built from an allowlist (home, user, locale, temp folder,
terminal) and then scrubbed of every API key variable, so only the
subscription login can work. Every record holds the `--version` of the
binary that ran and the pinned model from `freshness/config.json`
(`eval_models`); without that key, or when the version cannot be read, the
runner refuses to start. It also refuses unless `claude auth status --json`
reports `authMethod: claude.ai`, and unless the Codex `auth.json` has
`auth_mode: chatgpt` and no stored API key.

Usage (from the repo root):

    python3 -m freshness.evals.execute --cli claude --skill zz-canary --case p1 --dry
    python3 -m freshness.evals.execute --cli codex --skill zz-canary --case p1

`--dry` builds the sandbox, prints the argv and the sandbox tree, deletes it
and runs no CLI. Python 3.9+, standard library only.
"""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CONFIG_PATH = os.path.join(ROOT, 'freshness', 'config.json')
LOCAL_CONFIG_PATH = '~/.config/skills-catalog/freshness.json'

CLIS = ('claude', 'codex')
CANARY = 'zz-canary'
DEFAULT_TIMEOUT = 900
VERSION_TIMEOUT = 60
CODEX_PROFILE = 'catalog-eval'
CLAUDE_PERMISSION_MODE = 'acceptEdits'
SKILL_DIRS = (os.path.join('.claude', 'skills'), os.path.join('.agents', 'skills'))
# A fixture may not bring its own CLI folders (they would add skills) or git data.
FIXTURE_RESERVED = ('.git', '.claude', '.agents', '.codex')
# Codex features that reach the network outside the command sandbox, or add
# tools the bots' evals do not need. Off in every eval session.
CODEX_FEATURES_OFF = ('apps', 'plugins', 'remote_plugin', 'plugin_sharing', 'browser_use',
                      'browser_use_external', 'computer_use', 'image_generation', 'in_app_browser',
                      'skill_mcp_dependency_install', 'memories')
# Left out of every skill copy: the agent must not see what it is graded on.
COPY_IGNORE = ('evals.json', 'evals')  # at the skill folder's top level only

# The child environment starts from these names only.
ENV_KEEP = ('HOME', 'USER', 'LOGNAME', 'SHELL', 'LANG', 'TMPDIR', 'TERM', '__CF_USER_TEXT_ENCODING')
ENV_KEEP_PREFIXES = ('LC_',)
# Git in the session reads no user or system config (the home folder is unreadable).
ENV_GIT = {'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'}
# Shared temp folders. A session may read only its own temp folder (EVL-11).
SLASH_TMP = ('/tmp', '/private/tmp')
# Folders holding toolchain prefixes (a framework or app bundle's `bin` may widen to its parent).
TOOLCHAIN_TOPS = ('/Library/Frameworks', '/Applications', '/nix/store')
# And never holds these, even if a later change widens the allowlist.
API_KEY_VARS = (
    'ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'OPENAI_API_KEY', 'CODEX_API_KEY',
    'AZURE_OPENAI_API_KEY', 'GEMINI_API_KEY', 'GOOGLE_API_KEY', 'AWS_BEARER_TOKEN_BEDROCK',
    'GH_TOKEN', 'GITHUB_TOKEN',
)
API_KEY_PREFIXES = ('ANTHROPIC_', 'OPENAI_', 'CLAUDE_CODE_USE_')
API_KEY_SUFFIXES = ('_API_KEY', '_AUTH_TOKEN', '_ACCESS_TOKEN')

_VERSION = re.compile(r'\d+(?:\.\d+)+[0-9A-Za-z.+-]*')
_HOST = re.compile(r'^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$')
_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]*$')
_FIXTURE = re.compile(r'^[A-Za-z0-9_][A-Za-z0-9_-]*$')


class ExecuteError(Exception):
    """The executor refused to start or could not build the sandbox. Holds no secret."""


# ---------------------------------------------------------------------------
# Config


def eval_models(config):
    """`{"claude": model, "codex": model}` from freshness/config.json; refuses without it."""
    models = config.get('eval_models') if isinstance(config, dict) else None
    if not isinstance(models, dict):
        raise ExecuteError('freshness/config.json: eval_models is missing; evals will not start (EVL-2)')
    for cli in CLIS:
        value = models.get(cli)
        if not isinstance(value, str) or not value.strip():
            raise ExecuteError('freshness/config.json: eval_models.%s is missing; evals will not start' % cli)
    return {cli: models[cli] for cli in CLIS}


def load_eval_models(path=CONFIG_PATH):
    try:
        with open(path, encoding='utf-8') as handle:
            config = json.load(handle)
    except (OSError, ValueError) as exc:
        raise ExecuteError('cannot read freshness/config.json: ' + type(exc).__name__)
    return eval_models(config)


def load_local_path(path=LOCAL_CONFIG_PATH):
    """iwb's PATH (`path`) from the Mac half's untracked local config."""
    try:
        with open(os.path.expanduser(path), encoding='utf-8') as handle:
            local = json.load(handle)
    except FileNotFoundError:
        raise ExecuteError('no local config at %s; it must set `path` (iwb\'s PATH)' % LOCAL_CONFIG_PATH)
    except (OSError, ValueError) as exc:
        raise ExecuteError('cannot read %s: %s' % (LOCAL_CONFIG_PATH, type(exc).__name__))
    value = local.get('path') if isinstance(local, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise ExecuteError('%s has no `path` (iwb\'s PATH)' % LOCAL_CONFIG_PATH)
    return value


# ---------------------------------------------------------------------------
# Environment and binaries


def resolve_binary(cli, path):
    """The absolute path of `cli` on `path` (iwb's PATH), never the caller's PATH."""
    if cli not in CLIS:
        raise ExecuteError('unknown cli: %r' % (cli,))
    if not isinstance(path, str) or not path.strip():
        raise ExecuteError('no configured PATH for the CLIs (local config `path`)')
    found = shutil.which(cli, path=path)
    if not found:
        raise ExecuteError('%s is not on the configured PATH' % cli)
    return os.path.abspath(found)


def is_api_key_var(name):
    upper = name.upper()
    return (upper in API_KEY_VARS or upper.startswith(API_KEY_PREFIXES)
            or upper.endswith(API_KEY_SUFFIXES))


def child_env(path, home=None, codex_home=None, environ=None, tmpdir=None):
    """The child environment: an allowlist of the caller's, the configured PATH, no API keys."""
    environ = os.environ if environ is None else environ
    env = {}
    for key, value in environ.items():
        if key in ENV_KEEP or key.startswith(ENV_KEEP_PREFIXES):
            env[key] = value
    env['PATH'] = path
    env.update(ENV_GIT)
    if home is not None:
        env['HOME'] = home
    if codex_home is not None:
        env['CODEX_HOME'] = codex_home
    if tmpdir is not None:
        env['TMPDIR'] = tmpdir
        env['CLAUDE_CODE_TMPDIR'] = tmpdir
    for key in list(env):
        if is_api_key_var(key):
            del env[key]
    return env


def real_home(environ=None):
    environ = os.environ if environ is None else environ
    return environ.get('HOME') or os.path.expanduser('~')


def real_codex_home(environ=None):
    environ = os.environ if environ is None else environ
    return environ.get('CODEX_HOME') or os.path.join(real_home(environ), '.codex')


def _capture(argv, env, cwd, timeout=VERSION_TIMEOUT):
    try:
        proc = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              universal_newlines=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def cli_version(binary, env, cwd, timeout=VERSION_TIMEOUT):
    """The binary's version; refuses when it cannot be read (EVL-16)."""
    match = _VERSION.search(_capture([binary, '--version'], env, cwd, timeout) or '')
    if not match:
        raise ExecuteError('cannot read the version of %s; evals will not start' % os.path.basename(binary))
    return match.group(0)


def check_claude_login(binary, env, cwd, timeout=VERSION_TIMEOUT):
    """Refuse unless `claude auth status` reports a claude.ai subscription login (EVL-14)."""
    try:
        status = json.loads(_capture([binary, 'auth', 'status', '--json'], env, cwd, timeout) or '')
    except ValueError:
        status = None
    if not isinstance(status, dict) or status.get('loggedIn') is not True or status.get('authMethod') != 'claude.ai':
        raise ExecuteError('claude is not on a subscription login; evals will not start (EVL-14)')


def check_codex_login(auth_path):
    """Refuse unless the Codex login is a ChatGPT (subscription) login, not an API key (EVL-14)."""
    try:
        with open(auth_path, encoding='utf-8') as handle:
            auth = json.load(handle)
    except (OSError, ValueError):
        auth = None
    if not isinstance(auth, dict) or auth.get('auth_mode') != 'chatgpt' or auth.get('OPENAI_API_KEY'):
        raise ExecuteError('codex is not on a ChatGPT subscription login; evals will not start (EVL-14)')


# ---------------------------------------------------------------------------
# Case and sandbox


def _check_case(case):
    if not isinstance(case, dict):
        raise ExecuteError('case must be an object')
    skill, case_id, prompt = case.get('skill'), case.get('id'), case.get('prompt')
    if not isinstance(skill, str) or not _NAME.match(skill):
        raise ExecuteError('case needs a skill name')
    if not isinstance(case_id, str) or not _NAME.match(case_id):
        raise ExecuteError('case needs an id')
    if not isinstance(prompt, str) or not prompt.strip():
        raise ExecuteError('case needs a prompt')
    fixture = case.get('fixture', 'none')
    if fixture is None:
        fixture = 'none'
    if not isinstance(fixture, str) or not _FIXTURE.match(fixture):
        raise ExecuteError('case fixture must be a folder name or none')
    hosts = case.get('network') or []
    if not isinstance(hosts, list) or any(not isinstance(h, str) or not _HOST.match(h) for h in hosts):
        raise ExecuteError('case network must be a list of host names')
    return skill, case_id, prompt, fixture, sorted(set(hosts))


def catalog_skills(skills_root):
    """Names of the delivered skills: folders under `skills/` holding a SKILL.md."""
    folder = os.path.join(skills_root, 'skills')
    if not os.path.isdir(folder):
        raise ExecuteError('no skills/ folder in the catalog root')
    names = []
    for entry in sorted(os.listdir(folder)):
        path = os.path.join(folder, entry)
        if not entry.startswith('.') and os.path.isdir(path) and os.path.isfile(os.path.join(path, 'SKILL.md')):
            names.append(entry)
    return names


def skill_folder(skills_root, skill):
    """The case's own skill folder: under skills/, or .held/zz-canary for the canary."""
    if skill == CANARY:
        return os.path.join(skills_root, '.held', CANARY)
    return os.path.join(skills_root, 'skills', skill)


def _inside(path, parent):
    path, parent = os.path.realpath(path), os.path.realpath(parent)
    return path == parent or path.startswith(parent.rstrip(os.sep) + os.sep)


def _git(git, args, cwd):
    env = {'PATH': os.environ.get('PATH', ''), 'HOME': cwd, 'GIT_CONFIG_NOSYSTEM': '1',
           'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_TERMINAL_PROMPT': '0'}
    proc = subprocess.run([git] + args, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                          universal_newlines=True, check=False)
    if proc.returncode != 0:
        raise ExecuteError('git %s failed in the sandbox' % args[0])


def build_repo(repo, skills_root, skill, fixture):
    """Fill `repo` with the fixture and the catalog skills, then make it a one-commit git repo."""
    names = catalog_skills(skills_root)
    own = skill_folder(skills_root, skill)
    if not os.path.isfile(os.path.join(own, 'SKILL.md')):
        raise ExecuteError('case skill %s is not a catalog skill' % skill)
    os.makedirs(repo)
    if fixture != 'none':
        source = os.path.join(own, 'evals', fixture)
        if not os.path.isdir(source) or os.path.islink(source):
            raise ExecuteError('fixture evals/%s of %s is missing' % (fixture, skill))
        for base, dirs, files in os.walk(source):
            for entry in dirs + files:
                if entry.lower() in FIXTURE_RESERVED:  # macOS folders ignore case
                    raise ExecuteError('fixture evals/%s of %s holds %s' % (fixture, skill, entry))
                if os.path.islink(os.path.join(base, entry)):
                    raise ExecuteError('fixture evals/%s of %s holds a symlink' % (fixture, skill))
        for entry in sorted(os.listdir(source)):
            src, dst = os.path.join(source, entry), os.path.join(repo, entry)
            if os.path.isdir(src) and not os.path.islink(src):
                shutil.copytree(src, dst, symlinks=True)
            else:
                shutil.copy2(src, dst, follow_symlinks=False)
    copies = [(name, os.path.join(skills_root, 'skills', name)) for name in names]
    if skill == CANARY:
        copies.append((CANARY, own))

    def top_level_only(source):
        def ignore(folder, names):
            return [n for n in names if n in COPY_IGNORE] if folder == source else []
        return ignore
    for rel in SKILL_DIRS:
        for name, source in copies:
            shutil.copytree(source, os.path.join(repo, rel, name), symlinks=True,
                            ignore=top_level_only(source))
    git = shutil.which('git')
    if not git:
        raise ExecuteError('git is not installed')
    _git(git, ['init', '-q', '--template=', '-b', 'main', '.'], repo)
    _git(git, ['add', '-A'], repo)
    _git(git, ['-c', 'user.name=catalog-eval', '-c', 'user.email=catalog-eval',
               '-c', 'commit.gpgsign=false', '-c', 'core.hooksPath=' + os.devnull,
               'commit', '-q', '--no-verify', '-m', 'eval sandbox'], repo)


def toolchain_roots(path, home):
    """Folders on `path` (iwb's PATH) a codex session may read: each entry, or the
    folder holding it when it is a `bin` or `sbin` of a toolchain prefix (so
    `/opt/homebrew/bin` gives `/opt/homebrew`, where its symlinks point, but
    `/srv/checkout/bin` stays itself). Entries under `home` or `/tmp`, and
    entries holding `home`, are left out: those are user files, not a toolchain."""
    roots = []
    for entry in (path or '').split(os.pathsep):
        if not os.path.isabs(entry):
            continue
        entry = os.path.normpath(entry)
        parent = os.path.dirname(entry)
        if os.path.basename(entry) in ('bin', 'sbin') and _toolchain_prefix(parent):
            entry = parent
        # Under home or /tmp: user files. An ancestor of home (or /) would grant home.
        if (_inside(entry, home) or _inside(home, entry)
                or any(_inside(entry, t) for t in SLASH_TMP)):
            continue
        if entry not in roots:
            roots.append(entry)
    return roots


def _toolchain_prefix(folder):
    """A folder whose `bin` may be widened to the folder itself: a system or
    package-manager prefix, never an arbitrary folder such as another checkout."""
    return (folder in ('/usr', '/usr/local') or os.path.dirname(folder) == '/opt'
            or any(_inside(folder, top) and folder != top for top in TOOLCHAIN_TOPS))


def _toml_key(text):
    return json.dumps(text)  # a TOML basic string; paths hold no control characters


def codex_config(hosts, roots=()):
    """The scratch CODEX_HOME's config.toml for one case. `roots` are the toolchain
    folders the session may read (`toolchain_roots`)."""
    profile = 'permissions.' + CODEX_PROFILE
    lines = ['approval_policy = "never"', 'web_search = "disabled"',
             'default_permissions = "%s"' % CODEX_PROFILE]
    lines += ['', '[features]'] + ['%s = false' % name for name in CODEX_FEATURES_OFF]
    if hosts:
        lines.append('network_proxy = true')
    lines += ['', '[%s.filesystem]' % profile, '":minimal" = "read"', '":tmpdir" = "write"']
    lines += ['%s = "read"' % _toml_key(root) for root in roots]
    lines += ['%s = "deny"' % _toml_key(tmp) for tmp in SLASH_TMP]
    lines += ['', '[%s.filesystem.":workspace_roots"]' % profile, '"." = "write"',
              '', '[%s.network]' % profile]
    if not hosts:
        lines.append('enabled = false')
        return '\n'.join(lines) + '\n'
    lines += ['enabled = true', 'mode = "full"', 'allow_local_binding = false',
              '', '[%s.network.domains]' % profile]
    lines += ['"%s" = "allow"' % host for host in hosts]
    return '\n'.join(lines) + '\n'


def build_codex_home(home, environ=None):
    """A scratch HOME with an empty skill list and the real Codex subscription login."""
    auth = os.path.join(real_codex_home(environ), 'auth.json')
    check_codex_login(auth)
    codex_home = os.path.join(home, '.codex')
    os.makedirs(codex_home)
    os.symlink(auth, os.path.join(codex_home, 'auth.json'))
    return codex_home


def claude_read_limits(workdir, home):
    """`sandbox.filesystem` for one session: no reads under `home`, `/tmp` or the
    shared temp folder, except the session folder. The Bash sandbox's temp
    folder lies in the session's `tmp/` (`CLAUDE_CODE_TMPDIR`), so the shared
    `/tmp/claude-<uid>` stays denied."""
    workdir = os.path.realpath(workdir)
    home = os.path.realpath(home)
    deny = [home] + [tmp + '/*' for tmp in SLASH_TMP]
    # The shared temp folder (macOS: /var/folders/.../T) holds other sessions'
    # folders; under the home folder or /tmp it is denied already.
    shared = os.path.realpath(tempfile.gettempdir())
    if shared != os.sep and not _inside(shared, home) and not any(_inside(shared, t) for t in SLASH_TMP):
        deny.append(shared)
    allow = [workdir]
    return {'denyRead': deny, 'allowRead': allow}


def claude_settings(hosts, workdir, home):
    allow = ['Skill'] + ['WebFetch(domain:%s)' % host for host in hosts]
    deny = ['WebSearch'] + ([] if hosts else ['WebFetch'])
    return {
        'disableAllHooks': True,
        'permissions': {'allow': allow, 'deny': deny},
        'sandbox': {'enabled': True, 'autoAllowBashIfSandboxed': True, 'allowUnsandboxedCommands': False,
                    'network': {'allowedDomains': list(hosts)},
                    'filesystem': claude_read_limits(workdir, home)},
    }


def command(cli, binary, model, hosts, workdir=None, home=None):
    """argv for one session. Both CLIs read the prompt from stdin. `workdir` (the
    session folder) and `home` (the real home) set Claude Code's read limits."""
    if cli == 'claude':
        settings = claude_settings(hosts, workdir, home)
        return [binary, '-p', '--output-format', 'stream-json', '--verbose', '--model', model,
                '--permission-mode', CLAUDE_PERMISSION_MODE, '--setting-sources', 'project',
                '--strict-mcp-config', '--no-session-persistence',
                '--settings', json.dumps(settings, sort_keys=True, separators=(',', ':'))]
    # No -s: it would replace the catalog-eval permission profile.
    return [binary, 'exec', '--json', '--ephemeral', '-m', model, '-']


def new_workdir(environ=None):
    """A new empty session folder in the temp folder, or in `/tmp` when the temp
    folder lies under the home folder (the session may not read the home folder)."""
    base = tempfile.gettempdir()
    if _inside(base, real_home(environ)):
        base = SLASH_TMP[0]
    return tempfile.mkdtemp(prefix='catalog-eval-', dir=base)


class Sandbox:
    """One session's folder: the repo, and for codex the scratch home and its config."""

    def __init__(self, cli, case, skills_root, model, path, workdir_factory, environ=None):
        self.cli = cli
        self.skill, self.id, self.prompt, fixture, self.hosts = _check_case(case)
        if not isinstance(model, str) or not model.strip():
            raise ExecuteError('no pinned model for %s (freshness/config.json eval_models)' % cli)
        self.model = model
        self.binary = resolve_binary(cli, path)
        skills_root = os.path.abspath(skills_root)
        workdir = os.path.abspath(workdir_factory())
        # Refuse before owning the folder: cleanup deletes it, so a folder that
        # is not new, empty and apart from the catalog is never touched.
        try:
            empty = os.path.isdir(workdir) and not os.path.islink(workdir) and not os.listdir(workdir)
        except OSError:
            empty = False
        if not empty or _inside(workdir, skills_root) or _inside(skills_root, workdir):
            raise ExecuteError('the eval workdir must be a new empty folder apart from the catalog')
        user_home = real_home(environ)
        if _inside(workdir, user_home):
            # The session may not read the home folder (EVL-11), so its repo cannot live there.
            raise ExecuteError('the eval workdir must lie outside the home folder')
        self.workdir = workdir
        try:
            self.repo = os.path.join(self.workdir, 'repo')
            build_repo(self.repo, skills_root, self.skill, fixture)
            self.tmp = os.path.join(self.workdir, 'tmp')
            os.makedirs(self.tmp)
            codex_home = None
            if cli == 'codex':
                home = os.path.join(self.workdir, 'home')
                codex_home = build_codex_home(home, environ)
                with open(os.path.join(codex_home, 'config.toml'), 'w', encoding='utf-8') as handle:
                    handle.write(codex_config(self.hosts, toolchain_roots(path, user_home)))
            else:
                home = user_home
            self.env = child_env(path, home=home, codex_home=codex_home, environ=environ, tmpdir=self.tmp)
            self.argv = command(cli, self.binary, model, self.hosts, self.workdir, user_home)
        except BaseException:
            self.cleanup()
            raise

    @property
    def case_id(self):
        return '%s/%s' % (self.skill, self.id)

    def tree(self):
        """Every path in the sandbox, relative and sorted, without git internals."""
        out = []
        for base, dirs, files in os.walk(self.workdir):
            dirs[:] = sorted(d for d in dirs if not (d == '.git' and base == self.repo))
            rel = os.path.relpath(base, self.workdir)
            for name in sorted(dirs):
                out.append(os.path.join(rel, name) + '/' if rel != '.' else name + '/')
            for name in sorted(files):
                full = os.path.join(base, name)
                entry = os.path.join(rel, name) if rel != '.' else name
                out.append(entry + (' -> (real auth.json)' if os.path.islink(full) else ''))
        return sorted(out)

    def cleanup(self):
        shutil.rmtree(self.workdir, ignore_errors=True)


def _kill_group(proc):
    """End the CLI and every tool it spawned in its process group."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass


def _run_session(argv, prompt, cwd, env, timeout):
    """Run one session; return (exit, stdout). Partial output survives a timeout.

    The CLI leads its own process group, which is killed when the session
    ends, so no spawned tool outlives the sandbox. A tool that left the group
    and holds the pipe open cannot hang the runner: the final read is bounded.
    """
    try:
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, universal_newlines=True, start_new_session=True)
    except OSError as exc:
        raise ExecuteError('cannot run %s: %s' % (os.path.basename(argv[0]), type(exc).__name__))
    try:
        try:
            out, _ = proc.communicate(prompt, timeout=timeout)
            return proc.returncode, out or ''
        except subprocess.TimeoutExpired:
            pass
        _kill_group(proc)
        try:
            out, _ = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired as exc:
            out = exc.output or ''
            if isinstance(out, bytes):
                out = out.decode('utf-8', 'replace')
        return 124, out or ''
    finally:
        _kill_group(proc)
        if proc.poll() is None:
            proc.kill()
        if proc.stdout:
            proc.stdout.close()


def run_case(cli, case, skills_root, model, path, workdir_factory=None,
             timeout=DEFAULT_TIMEOUT, environ=None):
    """Run one eval case through one CLI in a throwaway sandbox and return its record.

    `case` is one evals.json case plus `skill` (its skill's folder name).
    `skills_root` is the catalog checkout (the folder holding `skills/` and
    `.held/`). `model` is the pinned model, `path` iwb's PATH.
    `workdir_factory()` returns a new empty folder outside the home folder
    (default `new_workdir`); it is deleted afterwards.
    """
    workdir_factory = workdir_factory or (lambda: new_workdir(environ))
    box = Sandbox(cli, case, skills_root, model, path, workdir_factory, environ)
    try:
        version = cli_version(box.binary, box.env, box.repo)
        if cli == 'claude':
            check_claude_login(box.binary, box.env, box.repo)
        start = time.monotonic()
        code, out = _run_session(box.argv, box.prompt, box.repo, box.env, timeout)
        seconds = round(time.monotonic() - start, 3)
    finally:
        box.cleanup()
    return {
        'cli': cli, 'cli_version': version, 'model': model, 'case_id': box.case_id,
        'trace_lines': [line for line in out.splitlines() if line.strip()],
        'exit': code, 'seconds': seconds,
    }


def dry_run(cli, case, skills_root, model, path, workdir_factory=None, environ=None, out=None):
    """Print the argv and the sandbox tree, then delete the sandbox. Runs no CLI."""
    out = sys.stdout if out is None else out
    workdir_factory = workdir_factory or (lambda: new_workdir(environ))
    box = Sandbox(cli, case, skills_root, model, path, workdir_factory, environ)
    try:
        print('eval dry run: %s %s model %s' % (cli, box.case_id, model), file=out)
        print('argv: ' + json.dumps(box.argv), file=out)
        print('stdin: the case prompt (%d characters)' % len(box.prompt), file=out)
        print('cwd: repo/', file=out)
        print('env: ' + ' '.join(sorted(box.env)), file=out)
        print('sandbox:', file=out)
        for entry in box.tree():
            print('  ' + entry, file=out)
        if cli == 'codex':
            print('codex config.toml:', file=out)
            with open(os.path.join(box.env['CODEX_HOME'], 'config.toml'), encoding='utf-8') as handle:
                for line in handle.read().splitlines():
                    print('  ' + line, file=out)
        return box.argv, box.tree()
    finally:
        box.cleanup()


# ---------------------------------------------------------------------------
# Entry point


def find_case(skills_root, skill, case_id):
    """One case from a skill's evals.json, with `skill` added."""
    if not _NAME.match(skill or ''):
        raise ExecuteError('bad skill name')
    folder = skill_folder(skills_root, skill)
    try:
        with open(os.path.join(folder, 'evals.json'), encoding='utf-8') as handle:
            evals = json.load(handle)
    except (OSError, ValueError):
        raise ExecuteError('no readable evals.json for %s' % skill)
    if not isinstance(evals, dict):
        raise ExecuteError('evals.json of %s is not an object' % skill)
    for section in ('positive', 'negative', 'execution'):
        cases = evals.get(section) or []
        if not isinstance(cases, list):
            raise ExecuteError('evals.json of %s: %s is not a list' % (skill, section))
        for case in cases:
            if isinstance(case, dict) and case.get('id') == case_id:
                return dict(case, skill=skill)
    raise ExecuteError('%s has no case %s' % (skill, case_id))


def main(argv=None, config_path=CONFIG_PATH, path=None):
    """Command line entry. The model comes from the tracked config and the PATH from
    the local config only; `config_path` and `path` exist for tests."""
    parser = argparse.ArgumentParser(prog='freshness.evals.execute',
                                     description='Run one eval case in a sandbox (EVL-2, EVL-11, EVL-14, EVL-16).')
    parser.add_argument('--cli', required=True, choices=CLIS)
    parser.add_argument('--skill', required=True)
    parser.add_argument('--case', required=True, dest='case_id')
    parser.add_argument('--dry', action='store_true', help='print argv and sandbox tree; run no CLI')
    parser.add_argument('--timeout', type=int, default=DEFAULT_TIMEOUT)
    args = parser.parse_args(argv)
    if args.timeout < 1:
        parser.error('--timeout must be positive')
    try:
        model = load_eval_models(config_path)[args.cli]
        path = path or load_local_path()
        case = find_case(ROOT, args.skill, args.case_id)
        if args.dry:
            dry_run(args.cli, case, ROOT, model, path)
            return 0
        record = run_case(args.cli, case, ROOT, model, path, timeout=args.timeout)
    except ExecuteError as exc:
        print('eval: ' + str(exc), file=sys.stderr)
        return 2
    print(json.dumps(record))
    return 0 if record['exit'] == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
