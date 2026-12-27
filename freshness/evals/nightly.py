"""The Mac half's eval step: run the due skills, score them, flag regressions, prove the canary.

Requirements: EVL-5, EVL-10 and the "from M6, every eval" clause of FRS-9 in
docs/SPEC.md. Contract: docs/DESIGN.md 7.2 (`catalog-last-verified` moves
only when evals pass, from M6), 7.3 (regression rule), 7.5 (output) and 7.6
(the canary). Python 3.9+, standard library only. Importing has no side
effects; nothing here starts a session, opens a network connection or writes
a file. `EvalStep` takes every outside effect as a parameter (`freshness.run`
builds the real ones).

One eval run (`EvalStep.run`)
-----------------------------

1. `schedule.due` and `schedule.order` (part 5) name the skills to run and
   why; with nothing due no session starts.
2. The canary (EVL-10): the `zz-canary` positive case runs once on each CLI
   first. A CLI whose canary did not fire is not used for the run, the run
   fails, and one `eval-canary` alert per CLI is raised; so does a canary
   session the executor refused or could not run. A canary session that hit
   a usage limit backs that CLI off (part 5) and is not a canary failure:
   the CLI is unused for the run and records no score, and the run stays
   ok. The `eval-canary` alert closes only after runs where the canary fired
   on both CLIs.
3. Each due skill runs every case of its `evals.json` up to
   `CASE_RUNS_PER_TRIGGER` times per CLI through part 4 (`run_case`), and
   part 3 parses each trace and grades the completed execution traces.
   Before every session `blocker` (part 5) is asked. While it reports
   pipeline work (a held iwb or prbot lock, or a running review), a run with
   `sleep` asks again every `WAIT_POLL_SECONDS`, for at most
   `WAIT_BUDGET_SECONDS` in total; this applies before the canary too. Work
   that is still there after that stops the whole run. A CLI at its cap or in
   backoff is skipped without waiting. A
   skill that could not finish on both CLIs keeps its outcomes so far in
   `state["evals"]["partial"]` and waits in the queue for the next run.
   When its trigger changes before it finishes, a CLI whose own inputs
   (content hash, CLI version, model) did not change keeps its outcomes and
   score there; a new upstream finding or a content change resets both.
   Each queued skill records, and prints, what blocked every CLI that has not
   scored it: a `blocker` string or fixed text, never an error message.
4. A CLI that finished every case of a skill gets one score in
   `state["evals"]["results"][skill][cli]`, and a passing score is also kept
   in `state["evals"]["passes"][skill][cli]` as the baseline for the next
   run. Once both CLIs are scored, `schedule.record_eval` records the inputs,
   so the skill is not due again until one changes (EVL-12).

Score (per skill and CLI)::

    {"fire_rate": int | None,          # percent of scored positive runs that fired
     "negative_fires": {case_id: int}, # runs of each negative case that fired it
     "execution_passes": {case_id: int},  # graded runs that met every expectation
     "execution_fails": {case_id: int},   # graded runs that missed one
     "runs": {case_id: int},           # sessions of each case (a usage-limited one is not a run)
     "unscored": {case_id: int},       # incomplete traces, stored without a score (EVL-4)
     "cli_version": str, "model": str, "at": iso, "hash": content hash,
     "flags": [str], "passed": bool}

A positive or negative run counts when its trace completed, or when it shows
the skill fired (the router's choice is visible even when a later tool call
failed). An execution run counts only when its trace completed and was
graded; an expectation the grader could not judge fails the run.

Regression rule (EVL-5), against the last passing score of the same skill
and CLI: the positive fire rate dropped by more than `REGRESSION_DROP`
points, a negative case fired in more than `NEGATIVE_MAX_FIRES` run, or an
execution case failed in `EXECUTION_FAIL_RUNS` or more runs. A fire rate
below `PASS_MIN_FIRE_RATE` is flagged too (`below-pass-bar`, the "skill
stopped triggering" row of DESIGN 7.5), so a skill whose evals cannot pass,
with or without an earlier pass, gets an issue that says why it is not
verified. Each flagged
score gives one `eval-regression` finding with subject `<skill>:<cli>`, so
`freshness.route` opens one `freshness` issue per skill and CLI and
`alerts.plan_findings` comments on it when a later run flags it again.

A regression is raised once per trigger: the eval is recorded as done and
the same trigger gets no fresh runs (EVL-13). So when the daily issue cap
(PIP-4) folds its issue into the storm issue, `park_folded` keeps the
finding in `state["evals"]["folded"]` and `take_folded` hands it back on the
next Mac run, which routes it again (issue #310). A parked finding is
dropped once a newer score of that skill and CLI replaces the one it came
from, the skill's content changes, or the skill leaves the catalog; the
newer score raises its own finding if it is still flagged.

A score passes when nothing is flagged, at least one positive run counted,
the fire rate is at least `PASS_MIN_FIRE_RATE` and every execution case
passed in a majority of its runs. `evals_ok` (FRS-9) is true for a skill
only when the latest score on every CLI passed, for the content hash, CLI
version and pinned model of this run.
"""

import copy
import json
import os
import re

from freshness import state as smod
from freshness.evals import execute
from freshness.evals import grade as gmod
from freshness.evals import plugin_eval
from freshness.evals import schedule
from freshness.evals import trace as tmod

CLIS = schedule.CLIS
CANARY = execute.CANARY
SECTIONS = ('positive', 'negative', 'execution')

REGRESSION_DROP = 25
NEGATIVE_MAX_FIRES = 1
EXECUTION_FAIL_RUNS = 2
PASS_MIN_FIRE_RATE = 50

WAIT_POLL_SECONDS = 60
WAIT_BUDGET_SECONDS = 2 * 60 * 60  # in total per run
_PIPELINE_REASONS = ('held:', 'running:')  # `schedule.yield_reason`

KIND_REGRESSION = 'eval-regression'
KIND_CANARY = 'eval-canary'

RESULTS_KEY = 'results'    # state["evals"]["results"][skill][cli] = latest score
PASSES_KEY = 'passes'      # state["evals"]["passes"][skill][cli] = last passing score
PARTIAL_KEY = 'partial'    # state["evals"]["partial"][skill] = {"trigger", "base", "keys", "outcomes", "scored"}
FOLDED_KEY = 'folded'      # state["evals"]["folded"][fp] = {"finding", "at"}: a regression the issue cap folded

# A CLI that stops on its usage limit says so in its output; such a session
# is not a result of the case (EVL-15).
_USAGE_LIMIT = re.compile(r'usage limit|rate limit|hit your (?:usage )?limit|limit reached|quota exceeded|'
                          r'out of (?:extra )?usage', re.IGNORECASE)

NOT_PASSED_NOTE = 'none, but not passed: no scored positive run or an execution case without a majority of passes'

CANARY_FILES = ['.held/zz-canary/evals.json', 'freshness/evals/execute.py', 'freshness/evals/trace.py']


# ---------------------------------------------------------------------------
# Cases


def load_cases(folder):
    """`[(section, case)]` from a skill's evals.json, or None when it has none or it is unreadable."""
    try:
        with open(os.path.join(folder, 'evals.json'), encoding='utf-8') as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    out = []
    for section in SECTIONS:
        for case in data.get(section) or ():
            if isinstance(case, dict) and isinstance(case.get('id'), str):
                out.append((section, case))
    return out or None


def run_key(cli, case_id):
    """The per-trigger run counter key: each CLI gets its own runs of a case."""
    return '%s:%s' % (cli, case_id)


def usage_limited(record, parsed):
    """True when a session ended on the CLI's usage limit, not on the case."""
    if parsed.get('complete'):
        return False
    return bool(_USAGE_LIMIT.search('\n'.join(record.get('trace_lines') or ())))


def parse(cli, record):
    lines = record.get('trace_lines') or ()
    return tmod.parse_claude(lines) if cli == 'claude' else tmod.parse_codex(lines)


# ---------------------------------------------------------------------------
# Scores and the regression rule (EVL-5)


def score(cases, outcomes, cli_version, model, content_hash, now):
    """One score from the outcomes of every case on one CLI (see the module doc)."""
    positive_runs = positive_fired = 0
    out = {'fire_rate': None, 'negative_fires': {}, 'execution_passes': {}, 'execution_fails': {},
           'runs': {}, 'unscored': {}, 'cli_version': cli_version, 'model': model, 'at': smod.iso(now),
           'hash': content_hash}
    for section, case in cases:
        cid = case['id']
        runs = outcomes.get(cid) or []
        out['runs'][cid] = len(runs)
        unscored = 0
        if section == 'execution':
            out['execution_passes'][cid] = out['execution_fails'][cid] = 0
        if section == 'negative':
            out['negative_fires'][cid] = 0
        for run in runs:
            if section == 'execution':
                if run.get('grade') is None:
                    unscored += 1
                elif run['grade'] == gmod.PASS:
                    out['execution_passes'][cid] += 1
                else:
                    out['execution_fails'][cid] += 1
                continue
            if not (run.get('complete') or run.get('fired')):
                unscored += 1
                continue
            if section == 'positive':
                positive_runs += 1
                positive_fired += 1 if run.get('fired') else 0
            elif run.get('fired'):
                out['negative_fires'][cid] += 1
        if unscored:
            out['unscored'][cid] = unscored
    if positive_runs:
        out['fire_rate'] = int(round(100.0 * positive_fired / positive_runs))
    return out


def flags(current, baseline):
    """What the regression rule flags in `current` against the last passing score `baseline` (EVL-5)."""
    found = []
    if baseline and baseline.get('fire_rate') is not None and current.get('fire_rate') is not None \
            and baseline['fire_rate'] - current['fire_rate'] > REGRESSION_DROP:
        found.append('fire-rate')
    if current.get('fire_rate') is not None and current['fire_rate'] < PASS_MIN_FIRE_RATE:
        found.append('below-pass-bar')  # the skill stopped triggering (DESIGN 7.5): say why it is not verified
    for cid, fires in sorted((current.get('negative_fires') or {}).items()):
        if fires > NEGATIVE_MAX_FIRES:
            found.append('negative:' + cid)
    for cid, fails in sorted((current.get('execution_fails') or {}).items()):
        if fails >= EXECUTION_FAIL_RUNS:
            found.append('execution:' + cid)
    return found


def passed(current):
    """True when `current` (with `flags` set) passes; see the module doc."""
    if current.get('flags') or current.get('fire_rate') is None or current['fire_rate'] < PASS_MIN_FIRE_RATE:
        return False
    for cid, passes in (current.get('execution_passes') or {}).items():
        if passes * 2 <= (current.get('runs') or {}).get(cid, 0):
            return False
    return True


def evals_ok(state, name, content_hash, versions, models):
    """FRS-9: the latest score of `name` passed on every CLI, for this content, CLI version and model."""
    if not content_hash or not versions or not models:
        return False
    evals = (state or {}).get('evals') or {}
    results = ((evals.get(RESULTS_KEY) or {}).get(name)) or {}
    for cli in CLIS:
        latest = results.get(cli)
        if not isinstance(latest, dict) or latest.get('passed') is not True:
            return False
        if latest.get('hash') != content_hash or latest.get('cli_version') != versions.get(cli) \
                or latest.get('model') != models.get(cli):
            return False
    return True


def _numbers(entry):
    if not entry:
        return '| none | | | | | |'
    negatives = ', '.join('%s %d' % kv for kv in sorted((entry.get('negative_fires') or {}).items())) or 'none'
    execution = ', '.join('%s %d/%d' % (cid, passes, (entry.get('runs') or {}).get(cid, 0))
                          for cid, passes in sorted((entry.get('execution_passes') or {}).items())) or 'none'
    rate = 'n/a' if entry.get('fire_rate') is None else '%d%%' % entry['fire_rate']
    return '| %s | %s | %s | %s | %s | %s |' % (entry.get('at') or '', rate, negatives, execution,
                                                entry.get('model') or '', entry.get('cli_version') or '')


def regression_finding(name, cli, current, baseline):
    """The `eval-regression` finding for one flagged score, with both runs' numbers (EVL-5)."""
    evidence = '\n'.join([
        'Flags: ' + ', '.join(current.get('flags') or ()),
        '',
        '| Run | At | Positive fire rate | Negative fires (of 3) | Execution passes | Model | CLI version |',
        '| --- | --- | --- | --- | --- | --- | --- |',
        '| last pass ' + _numbers(baseline),
        '| this run ' + _numbers(current),
    ])
    return {'kind': KIND_REGRESSION, 'skill': name, 'subject': '%s:%s' % (name, cli),
            'file': 'skills/%s/evals.json' % name, 'line': None, 'evidence': evidence, 'fix': None}


def park_folded(state, fp, finding):
    """Keep a regression whose issue the daily cap folded, with the `at` of the score it came from (issue #310)."""
    cli = finding['subject'].rsplit(':', 1)[-1]
    evals = schedule.section(state)
    latest = ((evals.get(RESULTS_KEY) or {}).get(finding['skill']) or {}).get(cli) or {}
    folded = evals.get(FOLDED_KEY)
    if not isinstance(folded, dict):
        folded = evals[FOLDED_KEY] = {}
    folded[fp] = {'finding': copy.deepcopy(finding), 'at': latest.get('at')}


def take_folded(state, skills, dry_run=False):
    """The parked regressions that still stand, taken out of the state (kept there on a dry run).

    `skills`: `{name: (folder, content hash)}`. One stands while its skill is
    in `skills` with the content its score was taken on, and the latest score
    of that skill and CLI is still the one it came from. Stale ones are
    dropped. One whose skill has no known content hash this run (its check
    failed) stays parked and is not raised.
    """
    evals = (state or {}).get('evals') or {}
    folded = evals.get(FOLDED_KEY)
    if not isinstance(folded, dict) or not folded:
        return []
    results = evals.get(RESULTS_KEY) or {}
    out = []
    for fp in sorted(folded):
        entry = folded[fp]
        finding = entry.get('finding') if isinstance(entry, dict) else None
        if isinstance(finding, dict) and finding.get('skill') in skills and finding.get('subject'):
            current_hash = (skills[finding['skill']] or (None, None))[1]
            if current_hash is None:
                continue  # content unknown this run (a failed check): neither raised nor dropped
            cli = finding['subject'].rsplit(':', 1)[-1]
            latest = (results.get(finding['skill']) or {}).get(cli) or {}
            if latest.get('flags') and latest.get('at') == entry.get('at') and latest.get('hash') == current_hash:
                out.append(copy.deepcopy(finding))
        if not dry_run:
            del folded[fp]
    return out


def add_plugin_evidence(findings, state):
    """Append each claude regression's latest `claude plugin eval` delta (EVL-9) to its evidence.

    A second signal only: it never adds, removes or changes a flag. Codex
    findings and skills with no plugin eval result are left as they are.
    """
    for found in findings:
        if found.get('kind') != KIND_REGRESSION or not str(found.get('subject') or '').endswith(':claude'):
            continue
        try:
            extra = plugin_eval.evidence(state, found['skill'])
        except (AttributeError, KeyError, TypeError, ValueError):  # a malformed entry never fails the run
            extra = []
        if extra:
            found['evidence'] = '\n'.join([found['evidence'], ''] + extra)
    return findings


def canary_alert(cli, run_id, reason):
    return {
        'kind': KIND_CANARY, 'subject': '%s:%s' % (CANARY, cli),
        'evidence': 'Run %s: the `zz-canary` positive case did not fire on %s (%s).' % (run_id, cli, reason),
        'what_happened': 'The eval canary must fire on both CLIs on every eval run (EVL-10). It did not, so '
                         'the eval harness or the %s CLI is broken and this run recorded no %s scores.'
                         % (cli, cli),
        'what_to_change': 'Re-run `python3 -m freshness.evals.execute --cli %s --skill zz-canary --case p1` '
                          'and start from `freshness/evals/execute.py` or `freshness/evals/trace.py`; '
                          'investigate; a no-code answer that names the fix is acceptable.' % cli,
        'files': list(CANARY_FILES),
        'acceptance': 'none: closes when the next run is clean',
    }


# ---------------------------------------------------------------------------
# The step


class EvalStep:
    """One eval run of the Mac half.

    `skills`: `{name: (folder, content_hash)}` for every delivered skill.
    `versions`, `models`: `{cli: value}`. `run_case(cli, case) -> record`
    (part 4), `grade_call(prompt) -> reply` (the grader), `blocker(cli)`
    -> reason or None (part 5, `cli=None` asks only about the pipeline locks),
    `clock()` -> aware UTC time. `canary_folder` holds the canary's evals.json.
    `sleep(seconds)` waits for pipeline work to finish; None never waits.
    """

    def __init__(self, state, skills, versions, models, run_case, grade_call, blocker, clock, run_id,
                 canary_folder, upstream_hits=None, dry_run=False, out=None, sleep=None):
        # A dry run plans against a copy, so it changes nothing.
        self.state = copy.deepcopy(state) if dry_run else state
        self.skills = skills
        self.versions = versions
        self.models = models
        self.run_case = run_case
        self.grade_call = grade_call
        self.blocker = blocker
        self.clock = clock
        self.run_id = run_id
        self.canary_folder = canary_folder
        self.upstream_hits = upstream_hits or {}
        self.dry_run = dry_run
        self.out = out or (lambda text: None)
        self.sleep = sleep
        self.wait_left = WAIT_BUDGET_SECONDS
        self.findings = []
        self.alerts = []
        self.errors = []
        self.canary = {}      # cli -> True (fired) | False (did not fire)
        self.sessions = 0
        self.active = []
        self.blocked = {}     # cli -> why it is not used or stopped this run (published: no error text)
        self.pipeline_lock = None  # the lock that stopped the whole run
        self.scored = []      # (name, cli) scored this run

    # -- planning ----------------------------------------------------------

    def _evals(self):
        return schedule.section(self.state)

    def plan(self):
        """`[(name, reasons)]` to try this run; queued skills that left the catalog are dropped."""
        hashes = {name: h for name, (_folder, h) in self.skills.items() if h}
        due = schedule.due(hashes, self.state, self.versions, self.models, sorted(self.upstream_hits))
        if not self.dry_run:
            queue = self._evals()['queue']
            partials = self._partials()
            for name in list(queue) + list(partials):
                if name not in hashes:
                    queue.pop(name, None)
                    partials.pop(name, None)
        return [(n, r) for n, r in schedule.order(due, self.state) if n in hashes]

    def _trigger(self, name, content_hash):
        """The trigger key, and its base without the upstream finding (a resumed partial keeps its trigger)."""
        base = schedule.trigger_key(content_hash, self.versions, self.models)
        hits = sorted(self.upstream_hits.get(name) or ())
        trigger = schedule.trigger_key(content_hash, self.versions, self.models, ','.join(hits)) if hits else base
        partial = self._partials().get(name)
        if not hits and isinstance(partial, dict) and partial.get('base') == base and partial.get('trigger'):
            trigger = partial['trigger']
        return trigger, base

    def _partial(self, name, content_hash):
        """The progress of `name` this run starts from; `state` is not changed.

        `keys[cli]` identifies the inputs of that CLI alone. When the trigger
        changed, a CLI with the same key keeps its outcomes and score, so a
        new version of the other CLI does not run it again. An upstream
        finding named this run resets both.
        """
        trigger, base = self._trigger(name, content_hash)
        keys = {cli: schedule.trigger_key(content_hash, {cli: self.versions.get(cli)},
                                          {cli: self.models.get(cli)}) for cli in CLIS}
        stored = ((self.state.get('evals') or {}).get(PARTIAL_KEY) or {}).get(name)
        if not isinstance(stored, dict):
            stored = {}
        if stored.get('trigger') == trigger:
            return dict(stored, keys=keys)  # same trigger, so the same inputs
        before = {} if self.upstream_hits.get(name) else stored.get('keys') or {}
        kept = [cli for cli in CLIS if before.get(cli) == keys[cli]]
        return {'trigger': trigger, 'base': base, 'keys': keys,
                'outcomes': {cli: v for cli, v in (stored.get('outcomes') or {}).items() if cli in kept},
                'scored': [cli for cli in stored.get('scored') or () if cli in kept]}

    def _partials(self):
        evals = self._evals()
        if not isinstance(evals.get(PARTIAL_KEY), dict):
            evals[PARTIAL_KEY] = {}
        return evals[PARTIAL_KEY]

    def _queue(self, name, reasons, partial, now, why=None, skill_why=None):
        """Queue `name` with what blocked each CLI that has not scored it.

        `why` covers a CLI with no reason of its own; `skill_why` stops the
        skill on every CLI, so it replaces a CLI's own reason.
        """
        blocked = {cli: skill_why or self.blocked.get(cli) or why for cli in CLIS if cli not in partial['scored']}
        blocked = {cli: reason for cli, reason in blocked.items() if reason}
        schedule.enqueue(self.state, name, reasons, now, blocked=blocked)
        self.out('evals: %s queued: %s' % (name, schedule.blocked_text(blocked)))

    def print_plan(self, ordered):
        canary_cases = load_cases(self.canary_folder) or []
        self.out('evals: would run the zz-canary positive case once on %s first (EVL-10)'
                 % ' and '.join(CLIS))
        if not canary_cases:
            self.out('evals: the zz-canary evals.json has no case; the run would fail')
        for cli in CLIS:
            reason = self.blocker(cli)
            if reason:
                self.out('evals: %s would not start now: %s' % (cli, reason))
        total = 0
        for name, reasons in ordered:
            folder, content_hash = self.skills[name]
            cases = load_cases(folder) or []
            partial = self._partial(name, content_hash)
            for cli in CLIS:
                done = partial['outcomes'].get(cli) or {}
                count = 0 if cli in partial['scored'] else sum(
                    min(schedule.case_runs_left(self.state, name, run_key(cli, case['id']), partial['trigger']),
                        schedule.CASE_RUNS_PER_TRIGGER - len(done.get(case['id']) or ()))
                    for _section, case in cases)
                total += count
                self.out('evals: would run %s on %s: %d sessions (%s)' % (name, cli, count, ', '.join(reasons)))
        self.out('evals: %d skills due, %d sessions planned, none started (dry run)' % (len(ordered), total))

    # -- sessions ------------------------------------------------------------

    def _blocker(self, cli):
        """`blocker(cli)`, after waiting out pipeline work while the run's wait budget lasts (EVL-15)."""
        reason = self.blocker(cli)
        waited = False
        while reason and reason.startswith(_PIPELINE_REASONS) and self.sleep is not None and self.wait_left > 0:
            if not waited:
                self.out('evals: waiting for pipeline work: %s (EVL-15)' % reason)
                waited = True
            seconds = min(WAIT_POLL_SECONDS, self.wait_left)
            self.sleep(seconds)
            self.wait_left -= seconds
            reason = self.blocker(cli)
        return reason

    def _session(self, cli, case):
        """Start one session (counted against the day's cap) and return `(record, parsed, usage_limit)`."""
        now = smod.require_utc(self.clock())
        schedule.record_session(self.state, cli, now)
        self.sessions += 1
        record = self.run_case(cli, case)
        parsed = parse(cli, record)
        limited = usage_limited(record, parsed)
        schedule.record_session_result(self.state, cli, smod.require_utc(self.clock()), limited)
        if record.get('cli_version') and record['cli_version'] != self.versions.get(cli):
            raise execute.ExecuteError('%s changed version during the run' % cli)
        return record, parsed, limited

    def _start_failed(self, cli, err):
        self.blocked[cli] = 'session failed'
        self.errors.append('%s session failed: %s' % (cli, err))
        if cli in self.active:
            self.active.remove(cli)

    def run_canary(self):
        cases = [c for s, c in (load_cases(self.canary_folder) or []) if s == 'positive']
        if not cases:
            self.errors.append('the zz-canary evals.json has no positive case (EVL-10)')
            self.blocked.update(dict.fromkeys(CLIS, 'no canary case'))
            return
        case = dict(cases[0], skill=CANARY)
        for cli in CLIS:
            reason = self._blocker(cli)
            if reason:
                self.blocked[cli] = reason
                self.out('evals: %s not used this run: %s' % (cli, reason))
                continue
            try:
                _record, parsed, limited = self._session(cli, case)
            except execute.ExecuteError as err:
                # The harness could not even start the canary: as broken as a canary that did not fire.
                self._start_failed(cli, err)
                self.blocked[cli] = 'canary session failed'
                self.canary[cli] = False
                self.alerts.append(canary_alert(cli, self.run_id, 'the session failed: %s' % err))
                continue
            if limited:
                self.blocked[cli] = 'usage limit'
                self.out('evals: %s hit its usage limit on the canary; backing off (EVL-15)' % cli)
                continue
            fired = CANARY in (parsed.get('fired') or ())
            self.canary[cli] = fired
            if fired:
                self.active.append(cli)
            else:
                self.blocked[cli] = 'canary did not fire'
                why = parsed.get('reason') or 'trace complete, no fire'
                self.errors.append('the zz-canary did not fire on %s (EVL-10)' % cli)
                self.alerts.append(canary_alert(cli, self.run_id, why))

    def _outcome(self, section, case, parsed):
        out = {'fired': case['skill'] in (parsed.get('fired') or ()), 'complete': bool(parsed.get('complete')),
               'grade': None}
        if section == 'execution' and out['complete']:
            graded = gmod.grade(parsed, case.get('expectations') or [], self.grade_call)
            if graded is not None:
                out['grade'] = gmod.PASS if graded and all(g['result'] == gmod.PASS for g in graded) else gmod.FAIL
        return out

    def _run_cli(self, name, cases, cli, trigger, partial):
        """Run the remaining cases of `name` on `cli`; True when every case is done. Raises StopIteration on yield."""
        outcomes = partial['outcomes'].setdefault(cli, {})
        for section, raw in cases:
            case = dict(raw, skill=name)
            runs = outcomes.setdefault(case['id'], [])
            key = run_key(cli, case['id'])
            while len(runs) < schedule.CASE_RUNS_PER_TRIGGER \
                    and schedule.case_runs_left(self.state, name, key, trigger) > 0:
                reason = self._blocker(None)
                if reason:
                    self.pipeline_lock = reason
                    self.out('evals: stopped, pipeline work holds priority: %s (EVL-15)' % reason)
                    raise StopIteration
                reason = self._blocker(cli)
                if reason:
                    self.blocked[cli] = reason
                    self.out('evals: %s stopped: %s' % (cli, reason))
                    self.active.remove(cli)
                    return False
                try:
                    _record, parsed, limited = self._session(cli, case)
                except execute.ExecuteError as err:
                    self._start_failed(cli, err)
                    return False
                if limited:
                    # Not a run of the case: it keeps its 3 runs for after the backoff.
                    self.blocked[cli] = 'usage limit'
                    self.out('evals: %s hit its usage limit; backing off (EVL-15)' % cli)
                    self.active.remove(cli)
                    return False
                schedule.record_case_run(self.state, name, key, trigger)
                runs.append(self._outcome(section, case, parsed))
        return True

    def _finish_cli(self, name, cases, cli, content_hash, partial):
        evals = self._evals()
        partial.setdefault('scored', []).append(cli)
        if not any(partial['outcomes'].get(cli, {}).values()):
            # A trigger seen again has no runs left (EVL-13): keep the score it already has.
            self.out('evals: %s on %s: no runs left for this trigger; score kept' % (name, cli))
            return
        now = smod.require_utc(self.clock())
        current = score(cases, partial['outcomes'].get(cli) or {}, self.versions[cli], self.models[cli],
                        content_hash, now)
        baseline = ((evals.get(PASSES_KEY) or {}).get(name) or {}).get(cli)
        current['flags'] = flags(current, baseline)
        current['passed'] = passed(current)
        evals.setdefault(RESULTS_KEY, {}).setdefault(name, {})[cli] = current
        self.scored.append((name, cli))
        if current['passed']:
            evals.setdefault(PASSES_KEY, {}).setdefault(name, {})[cli] = current
        if current['flags']:
            self.findings.append(regression_finding(name, cli, current, baseline))
        self.out('evals: %s on %s: fire rate %s, %s' % (
            name, cli, 'n/a' if current['fire_rate'] is None else '%d%%' % current['fire_rate'],
            'passed' if current['passed'] else 'flags: ' + (', '.join(current['flags']) or NOT_PASSED_NOTE)))

    def run(self):
        """Plan and, unless a dry run, run the due skills. Changes only `state["evals"]`."""
        ordered = self.plan()
        if not ordered:
            self.out('evals: no skill is due (EVL-12)')
            return
        if self.dry_run:
            self.print_plan(ordered)
            return
        # An upstream finding is named in one run only, so its reset is saved
        # before anything can end the run early.
        partials = self._partials()
        for name, _reasons in ordered:
            if self.upstream_hits.get(name):
                partials[name] = self._partial(name, self.skills[name][1])
        reason = self._blocker(None)
        now = smod.require_utc(self.clock())
        if reason:
            self.out('evals: not started, pipeline work holds priority: %s (EVL-15)' % reason)
            for name, reasons in ordered:
                self._queue(name, reasons, self._partial(name, self.skills[name][1]), now, reason)
            return
        self.run_canary()
        for name, reasons in ordered:
            folder, content_hash = self.skills[name]
            cases = load_cases(folder)
            if not cases:
                self.errors.append('%s has no readable evals.json (EVL-1)' % name)
                if name in self._evals()['queue']:
                    self._queue(name, reasons, self._partial(name, content_hash), now,
                                skill_why='no readable evals.json')
                continue
            partial = partials[name] = self._partial(name, content_hash)
            trigger = partial['trigger']
            for cli in CLIS:
                if self.pipeline_lock or cli in partial['scored'] or cli not in self.active:
                    continue
                try:
                    done = self._run_cli(name, cases, cli, trigger, partial)
                except StopIteration:
                    break
                if done:
                    self._finish_cli(name, cases, cli, content_hash, partial)
            if all(cli in partial['scored'] for cli in CLIS):
                schedule.record_eval(self.state, name, content_hash, self.versions, self.models,
                                     smod.require_utc(self.clock()))
                partials.pop(name, None)
            else:
                self._queue(name, reasons, partial, now, self.pipeline_lock)

    def canary_clean(self):
        """True when the canary ran and fired on both CLIs this run, so `eval-canary` alerts may close."""
        return all(self.canary.get(cli) is True for cli in CLIS)
