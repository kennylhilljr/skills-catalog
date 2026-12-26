"""When evals run: triggers, run caps, the day queue, yield and usage-limit backoff.

Requirements: EVL-12, EVL-13, EVL-15 (and the session count of EVL-14) in
docs/SPEC.md. Contract: docs/DESIGN.md 7.7. Python 3.9+, standard library
only. Importing has no side effects; nothing here starts a session, opens a
network connection or writes a file. Functions that change state change the
`state["evals"]` section of the dict they are given, nothing else.

State section, `state["evals"]`::

    skills[name] = {"hash": str, "cli": {cli: version}, "models": {cli: model},
                    "at": iso}                 # the inputs of the last eval
    runs[name][trigger] = {"seq": int, "cases": {case_id: int}}   # last TRIGGERS_KEPT
    queue[name] = {"since": "YYYY-MM-DD", "reasons": [reason],
                   "blocked": {cli: why}}      # from the last run that left it queued
    sessions = {"day": "YYYY-MM-DD", "started": {cli: int}}
    backoff[cli] = {"hours": int, "until": iso}

Only session counts are recorded, never spend (EVL-14). Every key is a dict
keyed by skill or CLI, so `freshness.run.merge_state` merges a concurrent
write key by key.

Triggers (EVL-12). A skill is due when its content hash differs from the
one of its last eval (`content`, which covers a skill never evaluated), when
the installed version of a CLI differs (`cli-version:<cli>`), when the
pinned model of a CLI differs (`model:<cli>`), or when an upstream finding
named it (`upstream`). Nothing else makes a skill due, so an unchanged skill
is never run on a schedule.

Caps (EVL-13). Each case runs at most `CASE_RUNS_PER_TRIGGER` times per
trigger. At most `eval_sessions_per_cli_per_day` sessions (tracked
`freshness/config.json`, default 40) start per CLI per UTC day. A due skill
that cannot start goes to the queue with the day it was first queued;
`order` puts the queue first the next day. Once any skill has been queued
for `QUEUE_ALERT_DAYS` days, the whole queue gives one `eval-queue` alert
for the existing alert path (`freshness.alerts.plan_alerts`), which
deduplicates by fingerprint. The skills share one queue, so one alert, not
one per skill, keeps a full re-evaluation from opening a storm.

Yield (EVL-15). `may_start` is false while iwb's `work.lock` or `tick.lock`
is held, or while a prbot review runs. iwb does not track prbot reviews
itself: the reviews iwb drives run inline under `work.lock`. A `prbot
watch` run (the queue job and the hourly pass) holds an exclusive `flock`
on `watch.lock` in prbot's config folder for the whole run, so a held
`watch.lock` blocks. A direct `prbot review <pr>` takes no lock, so the
process list (`ps`) is read too, and a command line that runs `prbot review`
or `prbot watch` blocks; a process list that cannot be read blocks as
well. The folders come from the untracked local config:
`iwb_work_dir` (iwb's `IWB_WORK`, default `~/.local/state/issue-worker-bots`)
and `prbot_config_dir` (prbot's `PRBOT_CONFIG_DIR`, default
`~/.config/prbot`).

A lock is checked without ever taking it, so a pass starting at the same
moment never finds it busy because of us: the file is opened read only
(never created), and the lock is read with `F_GETLK` on macOS, where flock
and fcntl locks share one table, or from `/proc/locks` on Linux. A file
that exists but is not locked (left by a finished pass) does not block. On
any other platform every lock counts as held, so evals never start there.

Backoff (EVL-15). A session that reports a usage limit stops that CLI for
1 hour, then 2, 4 and at most 8 hours for each further limit; a clean
session resets it.
"""

import datetime
import hashlib
import json
import os
import struct
import subprocess
import sys

from freshness import state as smod

CLIS = ('claude', 'codex')
CONFIG_KEY = 'eval_sessions_per_cli_per_day'
DEFAULT_SESSIONS_PER_CLI_PER_DAY = 40
CASE_RUNS_PER_TRIGGER = 3
TRIGGERS_KEPT = 32
QUEUE_ALERT_DAYS = 3
ALERT_KIND = 'eval-queue'
ALERT_SUBJECT = 'queue'
BACKOFF_FIRST_HOURS = 1
BACKOFF_MAX_HOURS = 8

IWB_WORK_DEFAULT = '~/.local/state/issue-worker-bots'
IWB_LOCKS = ('work.lock', 'tick.lock')
PRBOT_CONFIG_DEFAULT = '~/.config/prbot'
PRBOT_LOCK = 'watch.lock'

REASON_CONTENT = 'content'
REASON_UPSTREAM = 'upstream'

ALERT_FILES = ['freshness/evals/schedule.py', 'freshness/config.json']
ALERT_ACCEPTANCE = 'none: closes when the next run is clean'


# ---------------------------------------------------------------------------
# State section


def _empty_sessions():
    return {'day': '', 'started': {}}


def empty_section():
    return {'skills': {}, 'runs': {}, 'queue': {}, 'sessions': _empty_sessions(), 'backoff': {}}


def section(state):
    """The `evals` section of `state`, created and filled in place. Unknown keys are kept."""
    evals = state.get('evals')
    if not isinstance(evals, dict):
        evals = state['evals'] = {}
    for key, value in empty_section().items():
        if not isinstance(evals.get(key), dict):
            evals[key] = value
    sessions = evals['sessions']
    sessions.setdefault('day', '')
    if not isinstance(sessions.get('started'), dict):
        sessions['started'] = {}
    return evals


def _view(state):
    """Read-only view of the section: missing keys read as empty, `state` is not changed."""
    evals = (state or {}).get('evals')
    out = empty_section()
    if isinstance(evals, dict):
        for key in out:
            if isinstance(evals.get(key), dict):
                out[key] = evals[key]
    return out


# ---------------------------------------------------------------------------
# Triggers (EVL-12)


def _changed(last, key, current):
    """CLI names whose value in `current` differs from the one in `last[key]`; None values are unknown and skipped."""
    before = (last or {}).get(key) or {}
    return [cli for cli in sorted(current or {}) if current[cli] is not None and before.get(cli) != current[cli]]


def due(skills, state, cli_versions, models, upstream_hits=()):
    """The skills to run now and why: `{name: [reason, ...]}`, empty when nothing changed.

    `skills`: `{name: content_hash}` for every skill with evals.
    `cli_versions`: `{cli: installed version}`; `models`: `{cli: pinned model}`.
    `upstream_hits`: skill names an upstream finding named this run.
    Pure: `state` is not changed.
    """
    baseline = _view(state)['skills']
    hits = set(upstream_hits or ())
    out = {}
    for name in sorted(skills):
        last = baseline.get(name)
        reasons = []
        if not isinstance(last, dict) or last.get('hash') != skills[name]:
            reasons.append(REASON_CONTENT)
        if isinstance(last, dict):  # a skill never evaluated is due for its content alone
            reasons += ['cli-version:' + cli for cli in _changed(last, 'cli', cli_versions)]
            reasons += ['model:' + cli for cli in _changed(last, 'models', models)]
        if name in hits:
            reasons.append(REASON_UPSTREAM)
        if reasons:
            out[name] = reasons
    return out


def record_eval(state, name, content_hash, cli_versions, models, now):
    """Record that `name` was evaluated with these inputs: it leaves the queue and is not due again until one changes."""
    evals = section(state)
    evals['skills'][name] = {
        'hash': content_hash,
        'cli': {k: v for k, v in sorted((cli_versions or {}).items()) if v is not None},
        'models': {k: v for k, v in sorted((models or {}).items()) if v is not None},
        'at': smod.iso(now),
    }
    evals['queue'].pop(name, None)
    # `runs` is kept: the same trigger seen again (say an upstream finding
    # named twice) gets no fresh runs past CASE_RUNS_PER_TRIGGER.
    return state


# ---------------------------------------------------------------------------
# Runs per case per trigger (EVL-13)


def trigger_key(content_hash, cli_versions, models, upstream=None):
    """A stable id for one trigger of one skill: the inputs it runs against, plus the upstream finding if any."""
    doc = {'hash': content_hash, 'cli': dict(cli_versions or {}), 'models': dict(models or {}),
           'upstream': upstream}
    return hashlib.sha256(json.dumps(doc, sort_keys=True).encode('utf-8')).hexdigest()


def _trigger_entry(state, name, trigger):
    runs = _view(state)['runs'].get(name)
    entry = runs.get(trigger) if isinstance(runs, dict) else None
    return entry if isinstance(entry, dict) else None


def case_runs_left(state, name, case_id, trigger):
    """How many more times `case_id` of `name` may run for `trigger` (0 to CASE_RUNS_PER_TRIGGER). Pure."""
    entry = _trigger_entry(state, name, trigger)
    used = int(((entry or {}).get('cases') or {}).get(case_id) or 0)
    return max(0, CASE_RUNS_PER_TRIGGER - used)


def record_case_run(state, name, case_id, trigger):
    """Count one run of `case_id` for `trigger`; returns runs left.

    Counts are kept per trigger, so a trigger seen again after another one
    (a CLI version rolled back, an upstream finding named twice) gets no
    fresh runs. The `TRIGGERS_KEPT` most recent triggers of a skill are kept.
    """
    if case_runs_left(state, name, case_id, trigger) <= 0:
        raise ValueError('case already ran %d times for this trigger' % CASE_RUNS_PER_TRIGGER)
    runs = section(state)['runs']
    triggers = runs.get(name)
    if not isinstance(triggers, dict):
        triggers = runs[name] = {}
    entry = triggers.get(trigger)
    if not isinstance(entry, dict):
        seqs = [int(e.get('seq') or 0) for e in triggers.values() if isinstance(e, dict)]
        entry = triggers[trigger] = {'seq': max(seqs, default=0) + 1, 'cases': {}}
        for old in sorted(triggers, key=lambda k: int((triggers[k] or {}).get('seq') or 0)
                          if isinstance(triggers[k], dict) else 0)[:-TRIGGERS_KEPT]:
            del triggers[old]
    cases = entry.setdefault('cases', {})
    cases[case_id] = int(cases.get(case_id) or 0) + 1
    return CASE_RUNS_PER_TRIGGER - cases[case_id]


# ---------------------------------------------------------------------------
# Sessions per CLI per day (EVL-13, EVL-14)


def session_cap(config):
    """`eval_sessions_per_cli_per_day` from the tracked config, default 40; anything but a positive int is an error."""
    value = (config or {}).get(CONFIG_KEY, DEFAULT_SESSIONS_PER_CLI_PER_DAY)
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError('freshness/config.json: %s must be a positive integer' % CONFIG_KEY)
    return value


def _roll(evals, now):
    day = smod.day_of(now)
    if evals['sessions'].get('day') != day:
        evals['sessions'] = {'day': day, 'started': {}}
    return evals['sessions']


def sessions_started(state, cli, now):
    """Sessions started today (UTC) on `cli`. Pure."""
    sessions = _view(state)['sessions']
    if sessions.get('day') != smod.day_of(now):
        return 0
    return int((sessions.get('started') or {}).get(cli) or 0)


def record_session(state, cli, now):
    """Count one started session on `cli` today; returns today's count. A count, never spend (EVL-14)."""
    started = _roll(section(state), now)['started']
    started[cli] = int(started.get(cli) or 0) + 1
    return started[cli]


# ---------------------------------------------------------------------------
# Usage-limit backoff (EVL-15)


def backoff_until(state, cli, now):
    """The time `cli` may be used again, or None when it is not backed off now. Pure."""
    entry = _view(state)['backoff'].get(cli)
    if not isinstance(entry, dict):
        return None
    until = smod.parse_iso(entry.get('until'))
    if until is None or until <= smod.require_utc(now):
        return None
    return until


def record_usage_limit(state, cli, now):
    """`cli` reported a usage limit: back off 1 hour, doubling per further limit up to 8. Returns the hours."""
    backoff = section(state)['backoff']
    prev = backoff.get(cli)
    hours = BACKOFF_FIRST_HOURS
    if isinstance(prev, dict) and int(prev.get('hours') or 0) > 0:
        hours = min(int(prev['hours']) * 2, BACKOFF_MAX_HOURS)
    until = smod.require_utc(now) + datetime.timedelta(hours=hours)
    backoff[cli] = {'hours': hours, 'until': smod.iso(until)}
    return hours


def record_clean_session(state, cli):
    """A session on `cli` ended without a usage limit: the backoff starts again from 1 hour."""
    section(state)['backoff'].pop(cli, None)
    return state


def record_session_result(state, cli, now, usage_limit):
    """Record how a session ended; returns the backoff hours, or 0 after a clean session."""
    if usage_limit:
        return record_usage_limit(state, cli, now)
    record_clean_session(state, cli)
    return 0


# ---------------------------------------------------------------------------
# Yield to the pipeline (EVL-15)


def lock_paths(local_config=None):
    """The lock files that block a start: iwb's work.lock and tick.lock, and prbot's watch.lock."""
    local = local_config or {}
    work = os.path.expanduser(str(local.get('iwb_work_dir') or IWB_WORK_DEFAULT))
    prbot = os.path.expanduser(str(local.get('prbot_config_dir') or PRBOT_CONFIG_DEFAULT))
    return [os.path.join(work, name) for name in IWB_LOCKS] + [os.path.join(prbot, PRBOT_LOCK)]


def _held_darwin(fd):
    import fcntl
    # struct flock on macOS: off_t l_start, off_t l_len, pid_t l_pid, short l_type, short l_whence
    fmt = '@qqihh'
    arg = struct.pack(fmt, 0, 0, 0, fcntl.F_WRLCK, os.SEEK_SET)
    result = struct.unpack(fmt, fcntl.fcntl(fd, fcntl.F_GETLK, arg))
    return result[3] != fcntl.F_UNLCK


def _held_linux(st, proc_locks='/proc/locks'):
    """True if /proc/locks lists a lock on the file with stat `st`. Fields: id type mode access pid dev:inode start end."""
    want = '%02x:%02x:%d' % (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino)
    try:
        with open(proc_locks, encoding='ascii', errors='replace') as handle:
            lines = handle.read().splitlines()
    except OSError:
        return True  # cannot tell: yield
    for line in lines:
        fields = line.split()
        if '->' in fields:
            fields.remove('->')  # a waiter line: `id: -> TYPE ...`
        if len(fields) >= 6 and fields[5] == want:
            return True
    return False


def lock_held(path, platform=None):
    """True while another process holds a lock on `path`. Never creates, writes or locks the file."""
    platform = platform or sys.platform
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return False
    except OSError:
        return True  # exists but unreadable: yield
    try:
        if platform == 'darwin':
            return _held_darwin(fd)
        if platform.startswith('linux'):
            return _held_linux(os.fstat(fd))
        return True
    finally:
        os.close(fd)


PRBOT_NAMES = ('prbot', 'prbot.py')
PRBOT_REVIEW_COMMANDS = ('review', 'watch')
LAUNCH_WRAPPERS = ('env', 'caffeinate', 'nice', 'nohup', 'arch', 'time', 'sudo', 'exec', 'sh', 'bash', 'zsh')
PYTHON_VALUE_FLAGS = ('-W', '-X')


def _launch_token(args, i):
    """True if `args[i]` is part of a launch prefix: a wrapper, or a flag, value or assignment after one."""
    arg = args[i]
    if os.path.basename(arg) in LAUNCH_WRAPPERS:
        return True
    if i == 0:
        return '=' in arg
    return arg.startswith('-') or '=' in arg or arg.isdigit()


def list_processes(run=subprocess.run):
    """Command lines of the running processes, from `ps`; None when they cannot be read."""
    try:
        result = run(['ps', '-axo', 'args='], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.splitlines()


def prbot_review_running(processes):
    """True if a command line runs `prbot review` or `prbot watch` (a direct review takes no lock).

    Only the program itself counts, so `rg prbot review` does not block.
    """
    for line in processes:
        args = line.split()
        # prbot is the program, after any launch wrappers with their flags and values
        # (`nice -n 10`, `env X=1`, `sh -c "prbot review 3"`) and an interpreter with its
        # flags (`python3 -W ignore prbot review 12`); `rg prbot review` is not
        args = [a.strip('\'"') for a in args]
        i = 0
        while i < len(args) and _launch_token(args, i):
            i += 1
        if i < len(args) and os.path.basename(args[i]).startswith('python'):
            i += 1
            while i < len(args) and args[i].startswith('-'):
                i += 2 if args[i] in PYTHON_VALUE_FLAGS else 1
        if i + 1 < len(args) and os.path.basename(args[i]) in PRBOT_NAMES and args[i + 1] in PRBOT_REVIEW_COMMANDS:
            return True
    return False


def yield_reason(local_config=None, processes=list_processes):
    """Why pipeline work blocks a start (`held: <file name>`, `running: prbot review`), or None.

    `processes` returns the running command lines, or None when they cannot
    be read, which counts as a running review.
    """
    for path in lock_paths(local_config):
        if lock_held(path):
            return 'held: ' + os.path.basename(path)
    lines = processes()
    if lines is None:
        return 'running: process list unreadable'
    if prbot_review_running(lines):
        return 'running: prbot review'
    return None


def blocker(now, state=None, cli=None, config=None, local_config=None, processes=list_processes):
    """Why an eval session may not start now, or None.

    Checks the iwb and prbot locks, then for `cli` (when given) its usage
    backoff and today's session cap.
    """
    reason = yield_reason(local_config, processes)
    if reason:
        return reason
    if cli is not None:
        until = backoff_until(state, cli, now)
        if until is not None:
            return 'backoff: %s until %s' % (cli, smod.iso(until))
        if sessions_started(state, cli, now) >= session_cap(config):
            return 'cap: %s reached %d sessions today' % (cli, session_cap(config))
    return None


def may_start(now, state=None, cli=None, config=None, local_config=None, processes=list_processes):
    """True when an eval session may start now (EVL-13, EVL-15). Checking never takes a lock."""
    return blocker(now, state, cli, config, local_config, processes) is None


# ---------------------------------------------------------------------------
# Queue (EVL-13)


def enqueue(state, name, reasons, now, blocked=None):
    """Hold `name` for a later day; the day it was first queued is kept and the reasons are merged.

    `blocked`: `{cli: why it did not score the skill}`, replacing the previous
    value. It is published in the alert, so pass only fixed text or `blocker`
    strings, never an error message.
    """
    queue = section(state)['queue']
    entry = queue.get(name)
    if not isinstance(entry, dict) or not entry.get('since'):
        entry = queue[name] = {'since': smod.day_of(now), 'reasons': []}
    entry['reasons'] = sorted(set(entry.get('reasons') or []) | set(reasons or []))
    if blocked is not None:
        entry['blocked'] = dict(blocked)
    return state


def order(due_now, state):
    """The skills to try, queued ones first (oldest day, then name), then the rest by name: `[(name, reasons)]`.

    `due_now` is `due(...)`'s result. A queued skill keeps its queue reasons
    plus any new ones. Pure.
    """
    queue = _view(state)['queue']
    queued = sorted((n for n, e in queue.items() if isinstance(e, dict)),
                    key=lambda n: (str(queue[n].get('since') or ''), n))
    out = []
    for name in queued:
        reasons = sorted(set(queue[name].get('reasons') or []) | set(due_now.get(name) or []))
        out.append((name, reasons))
    out += [(name, list(due_now[name])) for name in sorted(due_now) if name not in queue]
    return out


def days_queued(state, name, now):
    """Whole UTC days since `name` was queued, or None when it is not queued. Pure."""
    entry = _view(state)['queue'].get(name)
    if not isinstance(entry, dict) or not entry.get('since'):
        return None
    try:
        since = datetime.date.fromisoformat(entry['since'])
    except (TypeError, ValueError):
        return QUEUE_ALERT_DAYS  # a damaged day: alert rather than wait forever or stop the pass
    return (smod.require_utc(now).date() - since).days


def blocked_text(blocked):
    """A queue entry's `blocked` value as `cli: why; cli: why`."""
    if not isinstance(blocked, dict) or not blocked:
        return 'not recorded'
    return '; '.join('%s: %s' % (cli, blocked[cli]) for cli in sorted(blocked))


def queue_alerts(state, now):
    """One `eval-queue` alert for the whole queue once any skill has waited QUEUE_ALERT_DAYS days, for `alerts.plan_alerts`.

    The skills wait on one shared queue, so a CLI version or model change
    that makes every skill due at once raises one alert, not one per skill.
    The subject is always `ALERT_SUBJECT` and the evidence names only the
    oldest valid queue day, so the fingerprint stays the same and the
    evidence stays the same on later days and as more skills pass the limit;
    the alert path keeps one issue with no new comments. The evidence moves
    only when the oldest queued skills leave the queue while later ones still
    wait, which gives at most one dated comment. `what_happened` lists the waiting skills
    and what blocked each CLI, as a snapshot from when the issue was opened.
    Returns `[]` when no skill has waited that long.
    """
    queue = _view(state)['queue']
    waiting = []
    for name in sorted(queue):
        days = days_queued(state, name, now)
        if days is not None and days >= QUEUE_ALERT_DAYS:
            waiting.append(name)
    if not waiting:
        return []
    days = []
    for name in waiting:
        try:
            days.append(datetime.date.fromisoformat(queue[name]['since']))
        except (TypeError, ValueError):
            continue  # a damaged day never stops the pass
    oldest = min(days).isoformat() if days else 'an unreadable day'
    lines = []
    for name in waiting:
        reasons = queue[name].get('reasons')
        reasons = [str(r) for r in reasons] if isinstance(reasons, list) else []
        lines.append('- `%s`: %s; blocked: %s' % (name, ', '.join(reasons) or 'none',
                                                  blocked_text(queue[name].get('blocked'))))
    return [{
        'kind': ALERT_KIND,
        'subject': ALERT_SUBJECT,
        'evidence': 'Oldest waiting skill queued since %s.' % oldest,
        'what_happened': '%d skill(s) have waited %d or more days in the eval queue (EVL-13). '
                         'Waiting when this issue was opened, with what blocked each CLI on the last run that '
                         'recorded it (a snapshot; later runs do not update it):\n\n%s'
                         % (len(waiting), QUEUE_ALERT_DAYS, '\n'.join(lines)),
        'what_to_change': 'Fix what blocks the CLIs above; raise `%s` in `freshness/config.json` only when '
                          'the blocker is the cap; investigate; a no-code answer that names the fix is '
                          'acceptable.' % CONFIG_KEY,
        'files': list(ALERT_FILES),
        'acceptance': ALERT_ACCEPTANCE,
    }]
