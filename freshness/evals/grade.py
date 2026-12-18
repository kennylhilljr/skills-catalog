"""Grade a completed eval trace against its expectations (SPEC EVL-4; DESIGN 7.3).

`grade(trace, expectations, call)` takes a parsed trace from
freshness/evals/trace.py, the case's `expectations[]` (strings) and
`call(prompt) -> reply`. The real `call` is `claude -p` on iwb's PATH
(`freshness.run.make_classifier`); tests pass a fake.

It refuses an incomplete trace: when `trace["complete"]` is not True it
returns None without calling, and the caller stores the trace without a score
(EVL-4). Otherwise it returns one entry per expectation, in order:

    {"expectation": str, "result": "pass" | "fail" | "error", "evidence": str}

The grader prompt holds only the expectation list and a trimmed transcript,
with home paths replaced by `~/`, and asks for strict JSON. A reply that is
not that JSON, a missing or non-boolean verdict, or a `call` that raises
gives "error" for the affected expectations, never "pass".

Python 3.9+, standard library only. Importing has no side effects.
"""

import json
import re

TRANSCRIPT_MAX = 12000
EXPECTATION_MAX = 500
EVIDENCE_MAX = 300

PASS = 'pass'
FAIL = 'fail'
ERROR = 'error'

_HOME = re.compile(r'(?<![A-Za-z0-9_.~-])/(?:Users|home)/[A-Za-z0-9._-]+(?=/|\b)')
_FENCE = re.compile(r'^```(?:json)?\s*\n(.*)\n```$', re.DOTALL)


def scrub_paths(text):
    """Replace `/Users/<name>` and `/home/<name>` with `~`."""
    return _HOME.sub('~', text)


def trimmed_transcript(trace, limit=TRANSCRIPT_MAX):
    """The trace transcript as text, keeping the end when it is too long."""
    entries = list(trace.get('transcript') or ())
    result_text = trace.get('result_text') or ''
    if result_text:
        entries.append('final result: ' + result_text)
    text = scrub_paths('\n'.join(str(e) for e in entries))
    if len(text) > limit:
        text = '[earlier transcript trimmed]\n' + text[-limit:]
    return text


def build_prompt(trace, expectations):
    lines = [
        'You grade a recorded AI coding-agent session against a list of expectations.',
        'Judge each expectation only from the transcript below. If the transcript does not show it, it fails.',
        '',
        'Expectations:',
    ]
    for number, expectation in enumerate(expectations, 1):
        lines.append('%d. %s' % (number, scrub_paths(str(expectation))[:EXPECTATION_MAX]))
    lines += [
        '',
        'Transcript:',
        '<<<TRANSCRIPT',
        trimmed_transcript(trace),
        'TRANSCRIPT>>>',
        '',
        'Reply with strict JSON only, no prose and no code fence, in this shape:',
        '{"results": [{"index": 1, "pass": true, "evidence": "one short sentence"}]}',
        'Give exactly one entry per expectation, with "index" matching its number and "pass" a JSON boolean.',
    ]
    return '\n'.join(lines)


def _parse_reply(reply, count):
    """Map index to (pass, evidence), or None when the reply is not usable JSON."""
    if not isinstance(reply, str):
        return None
    text = reply.strip()
    match = _FENCE.match(text)
    if match:
        text = match.group(1).strip()
    try:
        data = json.loads(text)
    except ValueError:
        return None
    results = data.get('results') if isinstance(data, dict) else None
    if not isinstance(results, list):
        return None
    verdicts = {}
    for entry in results:
        if not isinstance(entry, dict):
            continue
        index = entry.get('index')
        verdict = entry.get('pass')
        if isinstance(index, bool) or not isinstance(index, int) or not 1 <= index <= count:
            continue
        if index in verdicts or not isinstance(verdict, bool):
            # A duplicate index is ambiguous and a non-boolean verdict is not
            # a verdict: either way that expectation is an error.
            verdicts[index] = None
            continue
        evidence = entry.get('evidence')
        verdicts[index] = (verdict, str(evidence)[:EVIDENCE_MAX] if evidence is not None else '')
    return verdicts


def grade(trace, expectations, call):
    """One pass, fail or error per expectation; None for an incomplete trace (EVL-4)."""
    if not isinstance(trace, dict) or trace.get('complete') is not True:
        return None
    expectations = [str(e) for e in (expectations or ())]
    if not expectations:
        return []
    try:
        reply = call(build_prompt(trace, expectations))
    except Exception as exc:  # noqa: BLE001 - any grader failure is an error, not a pass
        return [{'expectation': e, 'result': ERROR, 'evidence': 'grader call failed: %s' % type(exc).__name__}
                for e in expectations]
    verdicts = _parse_reply(reply, len(expectations))
    if verdicts is None:
        return [{'expectation': e, 'result': ERROR, 'evidence': 'grader reply was not the requested JSON'}
                for e in expectations]
    graded = []
    for number, expectation in enumerate(expectations, 1):
        verdict = verdicts.get(number)
        if verdict is None:
            graded.append({'expectation': expectation, 'result': ERROR, 'evidence': 'no verdict for this expectation'})
        else:
            graded.append({'expectation': expectation, 'result': PASS if verdict[0] else FAIL, 'evidence': verdict[1]})
    return graded
