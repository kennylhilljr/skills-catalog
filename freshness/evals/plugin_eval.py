#!/usr/bin/env python3
"""`claude plugin eval` with-and-without delta, a second eval signal (EVL-9).

DESIGN 7.3, last bullet: for Claude Code 2.1.269 or later, `claude plugin
eval` over a generated plugin wrapping the catalog gives a with-and-without
delta per case. It is a could-have (P3) signal next to the trigger and
behavior tiers of parts 3 to 6:

- It never fails a run and never opens an issue on its own. Part 6's
  regression rule ignores it; part 6 may add `evidence(...)` lines to the
  body of a regression issue it opens for the same skill.
- Below 2.1.269, when the version cannot be read, or when `claude plugin
  eval --help` does not exit 0, the run records the single note
  `plugin-eval: unavailable (<version>)` and does nothing else.

Gate
----

`probe(binary, env, cwd)` reads `claude --version`, compares it with
`MIN_VERSION` and runs `claude plugin eval --help`. `run(...)` probes once per
run, so the unavailable note appears once however many skills are due.

The generated plugin
--------------------

`build_plugin` writes, in a new empty folder from `workdir_factory` (outside
the catalog checkout, like part 4's sandbox; deleted afterwards):

- `plugin/.claude-plugin/plugin.json`: the manifest (`name`, `version`,
  `description`), the `plugin.json` format the upstream watch tracks
  (DESIGN 6.2, "Claude Code plugin and marketplace format").
- `plugin/skills/<name>/`: a copy of every delivered skill under `skills/`,
  without `evals.json` and `evals/`, so the agent cannot read what it is
  graded on. Held skills (`.held/`, including `zz-canary`) are never copied.
- `plugin/evals/<skill>--<id>/`: one case per eval case of the skill being
  run, as `prompt.md` (frontmatter `max_turns`, `allowed_tools`, `runs`;
  the body is the prompt) and `graders/*.md`. A positive or negative case gets
  the `tool_used: Skill` grader (`fired`), the "plugin fired" indicator.
  An execution case gets one `llm` grader per expectation, which is what
  the with and without scores measure.

A case with a fixture is left out and recorded as skipped: `claude plugin
eval` stages a workspace only through a case's `scaffold_script`, which runs
author bash outside the sandbox, and this runner never passes `--scaffold`.

Sandbox (part 4's rules: EVL-11, EVL-14, EVL-16)
------------------------------------------------

- The binary is `claude` on iwb's PATH (`execute.resolve_binary`), and the
  child environment is `execute.child_env`: an allowlist with no API key
  variable, so only the subscription login works. `execute.check_claude_login`
  must report a claude.ai login before any eval session starts.
- The agent and the judge both use the pinned model (`eval_models.claude`).
- No real checkout: the plugin and its results live only in the temp folder,
  the command runs with that folder as cwd, `--no-publish` keeps the report
  off claude.ai, no `--scaffold`, no `--allow-tools`, mocks stay at the
  default `record` (the plugin declares no MCP server), and the cases'
  `allowed_tools` are read-only (`Read`, `Glob`, `Grep`, `Skill`). `WebFetch`
  and `WebSearch` are disallowed in every case, so no case reaches the
  network, which is within what any case declares.
- `--threshold 0` so the exit status reflects a broken run, not a low score.
- The CLI leads its own process group, killed on exit or timeout
  (`execute._run_session`).

Limits and the caller's part
----------------------------

- The caller (part 6's Mac half step) owns EVL-13 and EVL-15: it calls
  `run` only when `schedule.may_start` allows a session and the daily cap
  has room, and adds the outcome's `sessions` (cases x runs x 2 arms per
  skill, failed runs included) to the claude tally. LLM grader calls are
  judge calls, not agent sessions, and are not counted. `DEFAULT_RUNS` is
  1 per arm to keep this second signal small; 3 is the most EVL-13 allows.
- `claude plugin eval` has no flag matching part 4's `--setting-sources
  project` or `--strict-mcp-config`, so user-level settings may reach its
  child sessions. That noise is equal in both arms, which is one reason the
  signal is advisory only.
- `fired` counts any Skill call, not only the skill under test.

Records
-------

Per case, keyed `<skill>/<id>`::

    {"with": float|None, "without": float|None, "delta": float|None,
     "fired": float|None, "cli_version": str, "model": str}

`fired` is the share of with-arm runs whose `fired` grader passed
(positive and negative cases). The scores come from
`cases[].aggregates` (`score`, `scoreWithout`, `delta`) of the
`--json` result, schema version 1 (recorded from Claude Code 2.1.345,
`tests/fixtures/evals/plugin/`). A value that is missing or not a number is
None. Skipped cases are listed separately with their reason.

Python 3.9+, standard library only. Importing has no side effects.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile

from freshness.evals import execute

MIN_VERSION = (2, 1, 269)
NOTE_PREFIX = 'plugin-eval'
PLUGIN_NAME = 'skills-catalog'
STATE_KEY = 'plugin_eval'
DEFAULT_RUNS = 1          # per arm; EVL-13 allows at most 3 per case per trigger
DEFAULT_TIMEOUT = 3600
HELP_TIMEOUT = 60
MAX_TURNS = 10
READ_ONLY_TOOLS = ('Read', 'Glob', 'Grep', 'Skill')
DISALLOWED_TOOLS = ('WebFetch', 'WebSearch')
SECTIONS = ('positive', 'negative', 'execution')
RESULT_SCHEMA = 1

_VERSION_NUMBERS = re.compile(r'^(\d+)\.(\d+)\.(\d+)')


class PluginEvalError(Exception):
    """The plugin eval could not run. Holds no secret. Never fails the freshness run.

    `sessions` is how many agent sessions the failed command may have started.
    """

    def __init__(self, message, sessions=0):
        super().__init__(message)
        self.sessions = sessions


# ---------------------------------------------------------------------------
# Gate


def version_tuple(version):
    """`'2.1.269 (Claude Code)'` -> (2, 1, 269); None when it does not parse."""
    match = _VERSION_NUMBERS.match((version or '').strip())
    return tuple(int(part) for part in match.groups()) if match else None


def version_ok(version):
    parsed = version_tuple(version)
    return parsed is not None and parsed >= MIN_VERSION


def unavailable_note(version):
    return '%s: unavailable (%s)' % (NOTE_PREFIX, version or 'unknown')


def _help_ok(binary, env, cwd, timeout=HELP_TIMEOUT):
    try:
        proc = subprocess.run([binary, 'plugin', 'eval', '--help'], cwd=cwd, env=env,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def probe(binary, env, cwd):
    """`{"available": bool, "cli_version": str|None, "note": str|None}`."""
    try:
        version = execute.cli_version(binary, env, cwd)
    except execute.ExecuteError:
        version = None
    if not version_ok(version) or not _help_ok(binary, env, cwd):
        return {'available': False, 'cli_version': version, 'note': unavailable_note(version)}
    return {'available': True, 'cli_version': version, 'note': None}


# ---------------------------------------------------------------------------
# The generated plugin


def load_cases(skills_root, skill):
    """Every case of a delivered skill's evals.json, with `section` added."""
    if skill == execute.CANARY or not execute._NAME.match(skill or ''):
        raise PluginEvalError('%r is not a delivered skill' % (skill,))
    path = os.path.join(skills_root, 'skills', skill, 'evals.json')
    try:
        with open(path, encoding='utf-8') as handle:
            evals = json.load(handle)
    except (OSError, ValueError):
        raise PluginEvalError('no readable evals.json for %s' % skill)
    cases = []
    for section in SECTIONS:
        entries = evals.get(section) if isinstance(evals, dict) else None
        for case in entries if isinstance(entries, list) else ():
            if isinstance(case, dict) and isinstance(case.get('id'), str) and execute._NAME.match(case['id']):
                cases.append(dict(case, section=section))
    return cases


def planned_sessions(skills_root, skill, runs=DEFAULT_RUNS):
    """Agent sessions `run_skill` would start for `skill` (cases it would write x runs x 2 arms). Writes nothing."""
    count = 0
    for case in load_cases(os.path.abspath(skills_root), skill):
        fixture = case.get('fixture') or 'none'
        prompt = case.get('prompt')
        if fixture != 'none' or not isinstance(prompt, str) or not prompt.strip():
            continue
        if case['section'] == 'execution' and not any(
                isinstance(e, str) and e.strip() for e in case.get('expectations') or ()):
            continue
        count += 1
    return count * runs * 2


def case_name(skill, case_id):
    return '%s--%s' % (skill, case_id)


def _yaml_list(items):
    return '[' + ', '.join(items) + ']'


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write(text)


def write_case(evals_dir, skill, case, runs):
    """Write one case; return None, or the reason it was skipped."""
    fixture = case.get('fixture') or 'none'
    if fixture != 'none':
        return 'fixture (needs a scaffold_script, which this runner never runs)'
    prompt = case.get('prompt')
    if not isinstance(prompt, str) or not prompt.strip():
        return 'no prompt'
    if case['section'] == 'execution':
        expectations = [e for e in case.get('expectations') or () if isinstance(e, str) and e.strip()]
        if not expectations:
            return 'no expectations'
        graders = [('expect-%d' % n, 'type: llm\nweight: 1', text.strip())
                   for n, text in enumerate(expectations, 1)]
    else:
        graders = [('fired', 'type: tool_used\ntool: Skill', '')]
    folder = os.path.join(evals_dir, case_name(skill, case['id']))
    _write(os.path.join(folder, 'prompt.md'),
           '---\nmax_turns: %d\nallowed_tools: %s\nruns: %d\n---\n\n%s\n'
           % (MAX_TURNS, _yaml_list(READ_ONLY_TOOLS), runs, prompt.strip()))
    for name, front, body in graders:
        _write(os.path.join(folder, 'graders', name + '.md'),
               '---\n%s\n---\n%s' % (front, body + '\n' if body else ''))
    return None


def build_plugin(plugin_dir, skills_root, skill, runs=DEFAULT_RUNS):
    """Write the plugin; return `{"cases": [case_id], "skipped": {case_id: reason}}`."""
    names = execute.catalog_skills(skills_root)
    if skill not in names:
        raise PluginEvalError('%s is not a delivered skill' % skill)
    cases = load_cases(skills_root, skill)
    os.makedirs(os.path.join(plugin_dir, '.claude-plugin'))
    _write(os.path.join(plugin_dir, '.claude-plugin', 'plugin.json'), json.dumps({
        'name': PLUGIN_NAME,
        'version': '0.0.0',
        'description': 'Generated for an eval run: the delivered catalog skills (EVL-9).',
    }, indent=2) + '\n')

    def top_level_only(source):
        def ignore(folder, entries):
            return [n for n in entries if n in execute.COPY_IGNORE] if folder == source else []
        return ignore
    for name in names:  # skills/ only: never .held/, never zz-canary
        source = os.path.join(skills_root, 'skills', name)
        shutil.copytree(source, os.path.join(plugin_dir, 'skills', name), symlinks=True,
                        ignore=top_level_only(source))
    evals_dir = os.path.join(plugin_dir, 'evals')
    written, skipped = [], {}
    for case in cases:
        reason = write_case(evals_dir, skill, case, runs)
        if reason:
            skipped[case['id']] = reason
        else:
            written.append(case['id'])
    return {'cases': written, 'skipped': skipped}


def command(binary, plugin_dir, model, runs, json_path, out_dir):
    return [binary, 'plugin', 'eval', plugin_dir,
            '--ablation', 'with-without', '--model', model, '--judge-model', model,
            '--runs', str(runs), '--threshold', '0', '--no-publish', '--trust-plugin',
            '--mocks', 'record', '--disallow-tools'] + list(DISALLOWED_TOOLS) + [
            '--json', json_path, '--output-dir', out_dir,
            '--report', os.path.join(out_dir, 'report.html')]


# ---------------------------------------------------------------------------
# Result parsing


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def parse_result(result, skill, cli_version, model):
    """`{"<skill>/<id>": record}` from a `claude plugin eval --json` result."""
    if not isinstance(result, dict) or result.get('schemaVersion') != RESULT_SCHEMA:
        raise PluginEvalError('unknown plugin eval result format')
    version = result.get('claudeVersion') if isinstance(result.get('claudeVersion'), str) else cli_version
    prefix = skill + '--'
    records = {}
    for case in result.get('cases') or ():
        if not isinstance(case, dict) or not isinstance(case.get('name'), str):
            continue
        if not case['name'].startswith(prefix):
            continue
        aggregates = case.get('aggregates') if isinstance(case.get('aggregates'), dict) else {}
        records['%s/%s' % (skill, case['name'][len(prefix):])] = {
            'with': _number(aggregates.get('score')),
            'without': _number(aggregates.get('scoreWithout')),
            'delta': _number(aggregates.get('delta')),
            'fired': _fired(case),
            'cli_version': version,
            'model': model,
        }
    return records


def _fired(case):
    """Share of with-arm runs whose `fired` grader passed; None without one.

    Claude Code 2.1.345 marks it with-only in some suites and scored in
    others, so the flag is not relied on.
    """
    arms = case.get('arms') if isinstance(case.get('arms'), dict) else {}
    seen = hits = 0
    for run_ in arms.get('with') or ():
        for grader in (run_.get('graders') if isinstance(run_, dict) else None) or ():
            if isinstance(grader, dict) and grader.get('name') == 'fired':
                seen += 1
                hits += grader.get('passed') is True
    return round(hits / seen, 4) if seen else None


def load_result(path, skill, cli_version, model):
    try:
        with open(path, encoding='utf-8') as handle:
            result = json.load(handle)
    except (OSError, ValueError):
        raise PluginEvalError('plugin eval wrote no readable result')
    return parse_result(result, skill, cli_version, model)


# ---------------------------------------------------------------------------
# Running


def _new_workdir(workdir_factory, skills_root):
    workdir = os.path.abspath(workdir_factory())
    try:
        empty = os.path.isdir(workdir) and not os.path.islink(workdir) and not os.listdir(workdir)
    except OSError:
        empty = False
    if not empty or execute._inside(workdir, skills_root) or execute._inside(skills_root, workdir):
        raise PluginEvalError('the plugin eval workdir must be a new empty folder apart from the catalog')
    return workdir


def run_skill(skill, skills_root, binary, env, model, cli_version, runs=DEFAULT_RUNS,
              workdir_factory=tempfile.mkdtemp, timeout=DEFAULT_TIMEOUT):
    """Run one skill's cases.

    Returns `{"cases": {case_id: record}, "skipped": {case_id: reason},
    "sessions": int}`, where `sessions` counts the agent sessions started
    (cases x runs x 2 arms) for the caller's EVL-13 tally.
    """
    skills_root = os.path.abspath(skills_root)
    workdir = _new_workdir(workdir_factory, skills_root)
    try:
        plugin_dir = os.path.join(workdir, 'plugin')
        built = build_plugin(plugin_dir, skills_root, skill, runs)
        skipped = {'%s/%s' % (skill, k): v for k, v in built['skipped'].items()}
        if not built['cases']:
            return {'cases': {}, 'skipped': skipped, 'sessions': 0}
        sessions = len(built['cases']) * runs * 2
        out_dir = os.path.join(workdir, 'out')
        os.makedirs(out_dir)
        json_path = os.path.join(out_dir, 'result.json')
        argv = command(binary, plugin_dir, model, runs, json_path, out_dir)
        # Part 4's session runner: the CLI leads its own process group, which is
        # killed when it ends or times out, so no per-run claude child outlives
        # the workdir.
        code, _ = execute._run_session(argv, '', workdir, env, timeout)
        if code == 124:
            raise PluginEvalError('plugin eval timed out or exited 124 for %s' % skill, sessions)
        if code != 0:
            raise PluginEvalError('plugin eval exited %d for %s' % (code, skill), sessions)
        try:
            cases = load_result(json_path, skill, cli_version, model)
        except PluginEvalError as exc:
            raise PluginEvalError(str(exc), sessions)
        return {'cases': cases, 'skipped': skipped, 'sessions': sessions}
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def run(skills, skills_root, model, path, runs=DEFAULT_RUNS, workdir_factory=tempfile.mkdtemp,
        timeout=DEFAULT_TIMEOUT, environ=None):
    """Run the plugin eval for the due `skills`. Never raises for a CLI or result problem.

    Returns `{"available", "cli_version", "notes": [str], "skills": {skill: result},
    "errors": {skill: str}, "sessions": int}`. `sessions` adds up the agent
    sessions of every skill, failed ones included, for the EVL-13 tally.
    When unavailable, `notes` holds the one
    `plugin-eval: unavailable (<version>)` line and nothing ran.
    """
    out = {'available': False, 'cli_version': None, 'notes': [], 'skills': {}, 'errors': {}, 'sessions': 0}
    skills_root = os.path.abspath(skills_root)
    try:
        binary = execute.resolve_binary('claude', path)
    except execute.ExecuteError:
        out['notes'].append(unavailable_note(None))
        return out
    env = execute.child_env(path, home=execute.real_home(environ), environ=environ)
    cwd = tempfile.gettempdir()
    gate = probe(binary, env, cwd)
    out['cli_version'] = gate['cli_version']
    if not gate['available']:
        out['notes'].append(gate['note'])
        return out
    out['available'] = True
    if not skills:
        return out
    try:
        execute.check_claude_login(binary, env, cwd)
    except execute.ExecuteError as exc:
        out['available'] = False
        out['notes'].append('%s: %s' % (NOTE_PREFIX, exc))
        return out
    for skill in skills:
        if skill == execute.CANARY:
            continue
        try:
            result = run_skill(skill, skills_root, binary, env, model, gate['cli_version'],
                               runs, workdir_factory, timeout)
            out['skills'][skill] = result
            out['sessions'] += result['sessions']
        except PluginEvalError as exc:
            out['errors'][skill] = str(exc)
            out['sessions'] += exc.sessions
        except execute.ExecuteError as exc:
            out['errors'][skill] = str(exc)
        except (OSError, ValueError, TypeError) as exc:  # never fails the freshness run
            out['errors'][skill] = 'plugin eval failed for %s: %s' % (skill, type(exc).__name__)
    return out


# ---------------------------------------------------------------------------
# State and part 6 evidence


def store(state, outcome, now):
    """Keep the latest per-skill results in `state["evals"]["plugin_eval"][skill]`.

    Keyed by skill so a concurrent write merges key by key. Part 6's
    regression rule does not read this key.
    """
    section = state.setdefault('evals', {}).setdefault(STATE_KEY, {})
    for skill, result in (outcome.get('skills') or {}).items():
        section[skill] = {'at': now, 'cli_version': outcome.get('cli_version'),
                          'cases': result.get('cases') or {}, 'skipped': result.get('skipped') or {}}
    return state


def _fmt(value, signed=False):
    if value is None:
        return 'n/a'
    return ('%+.2f' if signed else '%.2f') % value


def evidence(state, skill):
    """Markdown lines for a part 6 regression issue on `skill`; [] when there is no result."""
    entry = ((state.get('evals') or {}).get(STATE_KEY) or {}).get(skill)
    if not isinstance(entry, dict) or not entry.get('cases'):
        return []
    lines = ['`claude plugin eval` with-and-without delta (EVL-9, Claude Code %s, %s; a second signal, not part of the regression rule):'
             % (entry.get('cli_version') or 'unknown', entry.get('at') or 'unknown time')]
    for case_id in sorted(entry['cases']):
        record = entry['cases'][case_id]
        lines.append('- %s: with %s, without %s, delta %s' % (
            case_id, _fmt(record.get('with')), _fmt(record.get('without')), _fmt(record.get('delta'), True)))
    return lines
