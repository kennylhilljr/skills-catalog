"""Parse recorded eval traces: what fired, and whether the trace completed (SPEC EVL-3, EVL-4; DESIGN 7.3).

`parse_claude(lines)` reads `claude -p --output-format stream-json --verbose`
output and `parse_codex(lines)` reads `codex exec --json` output. `lines` is
any iterable of JSON lines (str or bytes); blank and non-JSON lines are
skipped. Both return:

    {"fired": [skill names], "complete": bool, "reason": str,
     "tool_calls": int, "result_text": str, "transcript": [str, ...]}

Fired (EVL-3). Claude Code: a `tool_use` of the `Skill` tool whose input
names the skill. Codex: a command or file-read event that reads
`<anything>/skills/<name>/SKILL.md`: a parsed `read` action, a `file_read`
item, or a shell command whose program prints files (`cat`, `sed`, `head`,
`dd if=...` and the others in `_READERS`). Firing is the router's choice, so
the call or read counts even when its result is an error or missing; that
makes the trace incomplete (EVL-4), not unfired. A mention in text, a listing
or `grep` of the skill folder, or a read of another file does not count.

Complete (EVL-4). A terminal result event, no permission denial, and every
tool call answered by a result. Otherwise `complete` is False and `reason` is
one of `cli-error`, `no-result`, `permission-denied` or
`unanswered-tool-call` (checked in that order). A complete trace has reason
"".

`transcript` is a short, ordered summary of the trace (assistant text, tool
calls and trimmed tool results) for the grader (freshness/evals/grade.py).

Python 3.9+, standard library only. Importing has no side effects.
"""

import json
import os
import re
import shlex

REASON_CLI_ERROR = 'cli-error'
REASON_NO_RESULT = 'no-result'
REASON_PERMISSION_DENIED = 'permission-denied'
REASON_UNANSWERED = 'unanswered-tool-call'

ENTRY_MAX = 400

# `<anything>/skills/<name>/SKILL.md`, also `.agents/skills/<group>/<name>/SKILL.md`.
_SKILL_MD = re.compile(r'(?:^|/)skills/(?:[^/\s\'"]+/)*?([A-Za-z0-9][A-Za-z0-9._-]*)/SKILL\.md$')
# Programs whose job is to print a file. `grep`, `rg`, `ls` and `find` are
# searches or listings, not reads.
_READERS = frozenset(('cat', 'tac', 'sed', 'head', 'tail', 'less', 'more', 'most', 'nl', 'bat', 'batcat', 'awk',
                      'gawk', 'cut', 'dd', 'od', 'xxd', 'hexdump', 'strings', 'fold', 'pr', 'iconv', 'base64',
                      'view', 'vim', 'vi', 'nvim', 'type', 'get-content', 'gc'))
# Programs that run the next word as the command (`env cat FILE`).
_PREFIXES = frozenset(('env', 'command', 'exec', 'sudo', 'doas', 'nice', 'nohup', 'time', 'busybox', 'toybox',
                       'stdbuf', 'timeout', 'xargs'))
_SHELLS = frozenset(('sh', 'bash', 'zsh', 'dash', 'fish', 'pwsh', 'powershell'))
# Options of a wrapper that take the next word as their value.
_PREFIX_OPTIONS = {
    'env': ('-u', '-C', '-S', '--unset', '--chdir', '--split-string'),
    'sudo': ('-u', '-g', '-h', '-p', '-C', '-D', '-U', '-r', '-t', '-T', '-R'),
    'doas': ('-u', '-C'),
    'nice': ('-n', '--adjustment'),
    'timeout': ('-s', '-k', '--signal', '--kill-after'),
    'stdbuf': ('-i', '-o', '-e'),
    'xargs': ('-I', '-n', '-P', '-L', '-d', '-E', '-s', '-a'),
}
_SEPARATORS = frozenset(('&&', '||', ';', ';;', '|', '|&', '&', '(', ')'))
_OUTPUT_REDIRECTS = frozenset(('>', '>>', '>|', '&>', '&>>', '>&'))
_CODEX_TOOL_TYPES = ('command_execution', 'mcp_tool_call', 'web_search', 'file_change', 'file_read')
_CODEX_DENIED = frozenset(('declined', 'denied', 'rejected'))


def _events(lines):
    for line in lines or ():
        if isinstance(line, bytes):
            line = line.decode('utf-8', 'replace')
        line = str(line).strip()
        if not line.startswith('{'):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def _short(value, limit=ENTRY_MAX):
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True)
    value = ' '.join(value.split())
    return value if len(value) <= limit else value[:limit - 3] + '...'


def _result(fired, complete, reason, tool_calls, result_text, transcript):
    return {'fired': fired, 'complete': complete, 'reason': '' if complete else reason,
            'tool_calls': tool_calls, 'result_text': result_text or '', 'transcript': transcript}


def _content_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return ' '.join(c.get('text', '') for c in content if isinstance(c, dict) and c.get('type') == 'text')
    return ''


def _skill_name(value):
    if not isinstance(value, str):
        return ''
    # A plugin skill is `plugin:name`; the catalog folder name is the last part.
    return value.strip().split(':')[-1].strip()


# ---------------------------------------------------------------------------
# Claude Code

def parse_claude(lines):
    """Parse `claude -p --output-format stream-json --verbose` lines."""
    skill_calls = []  # (tool_use_id, name)
    uses = []
    answered = {}
    result = None
    transcript = []
    for event in _events(lines):
        kind = event.get('type')
        if kind == 'result':
            result = event
            continue
        if kind not in ('assistant', 'user'):
            continue
        message = event.get('message') or {}
        content = message.get('content')
        if isinstance(content, str):
            if kind == 'assistant' and content.strip():
                transcript.append('assistant: ' + _short(content))
            continue
        for block in content if isinstance(content, list) else ():
            if not isinstance(block, dict):
                continue
            btype = block.get('type')
            if kind == 'assistant' and btype == 'text' and block.get('text', '').strip():
                transcript.append('assistant: ' + _short(block['text']))
            elif kind == 'assistant' and btype == 'tool_use':
                use_id = block.get('id') or ''
                uses.append(use_id)  # An empty id can never be answered.
                name = block.get('name') or ''
                transcript.append('tool call %s: %s' % (name, _short(block.get('input') or {})))
                if name == 'Skill':
                    skill = _skill_name((block.get('input') or {}).get('skill'))
                    if skill:
                        skill_calls.append((use_id, skill))
            elif kind == 'user' and btype == 'tool_result':
                use_id = block.get('tool_use_id') or ''
                if use_id:
                    answered[use_id] = answered.get(use_id, 0) + 1
                transcript.append('tool result%s: %s' % (
                    ' (error)' if block.get('is_error') else '', _short(_content_text(block.get('content')))))

    fired = []
    for _use_id, skill in skill_calls:
        if skill not in fired:
            fired.append(skill)
    tool_calls = len(uses)
    result_text = ''
    if result is not None and isinstance(result.get('result'), str):
        result_text = result['result']

    if result is not None and (result.get('is_error') or str(result.get('subtype') or 'success') != 'success'):
        return _result(fired, False, REASON_CLI_ERROR, tool_calls, result_text, transcript)
    if result is None:
        return _result(fired, False, REASON_NO_RESULT, tool_calls, result_text, transcript)
    if result.get('permission_denials'):
        return _result(fired, False, REASON_PERMISSION_DENIED, tool_calls, result_text, transcript)
    calls = {}
    for use_id in uses:
        calls[use_id] = calls.get(use_id, 0) + 1
    # Every call needs its own result: a repeated id needs as many results.
    if any(not use_id or answered.get(use_id, 0) < count for use_id, count in calls.items()):
        return _result(fired, False, REASON_UNANSWERED, tool_calls, result_text, transcript)
    return _result(fired, True, '', tool_calls, result_text, transcript)


# ---------------------------------------------------------------------------
# Codex

def _split_words(command):
    """Shell words, with operators (`;`, `&&`, `|`, `<`, `>`) as their own words."""
    # A newline ends a command like `;` does.
    lexer = shlex.shlex(command.replace('\n', ' ; '), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        return list(lexer)
    except ValueError:
        return command.split()


def _segments(words):
    segment = []
    for word in words:
        if word in _SEPARATORS:
            if segment:
                yield segment
            segment = []
        else:
            segment.append(word)
    if segment:
        yield segment


def _command_words(command):
    """Words of a command, with a `zsh -lc "..."` wrapper unwrapped."""
    if isinstance(command, list):
        words = [str(w) for w in command]
    else:
        words = _split_words(str(command or ''))
    for _ in range(3):
        if len(words) >= 3 and os.path.basename(words[0]) in _SHELLS and words[1].startswith('-') \
                and 'c' in words[1].lower():
            words = _split_words(str(words[2]))
        else:
            break
    return words


def _skill_from_path(path):
    match = _SKILL_MD.search(str(path or '').strip().strip('\'"'))
    return match.group(1) if match else ''


def _strip_prefixes(segment):
    """Drop `VAR=value` assignments and wrapper programs before the real one."""
    words = list(segment)
    while words:
        head = words[0]
        wrapper = os.path.basename(head).lower()
        if re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', head):
            words.pop(0)
        elif wrapper in _PREFIXES:
            words.pop(0)
            takes_value = _PREFIX_OPTIONS.get(wrapper, ())
            while words and words[0].startswith('-'):
                option = words.pop(0)
                if option == '--':
                    break
                if option in takes_value and words:
                    words.pop(0)
            if wrapper == 'timeout' and words and re.match(r'^\d+(?:\.\d+)?[smhd]?$', words[0]):
                words.pop(0)
        else:
            break
    return words


def _skills_read_by_command(command):
    names = []
    for segment in _segments(_command_words(command)):
        segment = _strip_prefixes(segment)
        if not segment:
            continue
        program = os.path.basename(segment[0]).lower()
        if program not in _READERS:
            continue
        args = segment[1:]
        skip = False
        for index, arg in enumerate(args):
            if skip:
                skip = False
                continue
            if arg in _OUTPUT_REDIRECTS:
                skip = True  # `> PATH` writes PATH.
                continue
            if arg == '<':
                continue  # `< PATH` reads PATH, the next word.
            if index and args[index - 1] in _OUTPUT_REDIRECTS:
                continue
            if program == 'dd':
                # `dd if=PATH` reads PATH; `of=PATH` writes it.
                if not arg.startswith('if='):
                    continue
                arg = arg[3:]
            name = _skill_from_path(arg)
            if name and name not in names:
                names.append(name)
    return names


def _skills_read_by_item(item):
    names = []
    # Newer CLIs annotate commands with parsed actions; a `read` action is a read.
    for key in ('command_actions', 'parsed_cmd', 'actions'):
        for action in item.get(key) or ():
            if isinstance(action, dict) and action.get('type') == 'read':
                name = _skill_from_path(action.get('path') or action.get('name'))
                if name and name not in names:
                    names.append(name)
    if item.get('type') == 'command_execution':
        for name in _skills_read_by_command(item.get('command')):
            if name not in names:
                names.append(name)
    elif item.get('type') == 'file_read':
        name = _skill_from_path(item.get('path') or item.get('file_path'))
        if name and name not in names:
            names.append(name)
    return names


def _item_failed(item):
    status = str(item.get('status') or '').lower()
    if status in ('failed',) or status in _CODEX_DENIED:
        return True
    code = item.get('exit_code')
    return isinstance(code, int) and code != 0


def _codex_entry(item):
    itype = item.get('type')
    if itype == 'agent_message':
        return 'assistant: ' + _short(item.get('text') or '')
    if itype == 'command_execution':
        entry = 'tool call shell: ' + _short(item.get('command') or '')
        output = item.get('aggregated_output')
        if output:
            entry += '\ntool result%s: %s' % (' (error)' if _item_failed(item) else '', _short(output))
        return entry
    if itype in _CODEX_TOOL_TYPES:
        return 'tool call %s: %s' % (itype, _short({k: v for k, v in item.items() if k not in ('id', 'type')}))
    return ''


def parse_codex(lines):
    """Parse `codex exec --json` lines."""
    started = {}  # id -> number of item.started events, for tool-like items
    completed = {}  # id -> number of item.completed events
    types = {}
    order = []
    terminal = None
    error = False
    denied = False
    fired = []
    transcript = []
    result_text = ''
    commentary = ''
    anonymous = 0
    for event in _events(lines):
        kind = event.get('type')
        if kind == 'turn.completed':
            terminal = event
        elif kind in ('turn.failed', 'error'):
            error = True
        elif kind in ('item.started', 'item.updated', 'item.completed'):
            item = event.get('item') or {}
            item_id = item.get('id') or ''
            if not item_id:
                # No id cannot be matched to another event: a start without one
                # is never answered, a completion without one stands alone.
                anonymous += 1
                item_id = '\0anonymous-%d' % anonymous
            itype = item.get('type')
            if itype == 'error' and str(item.get('severity') or '').lower() not in ('', 'warning', 'info'):
                error = True
            if itype == 'tool_call' or itype in _CODEX_TOOL_TYPES:
                if item_id not in types:
                    order.append(item_id)
                    types[item_id] = itype
                if kind == 'item.completed':
                    completed[item_id] = completed.get(item_id, 0) + 1
                elif kind == 'item.started':
                    started[item_id] = started.get(item_id, 0) + 1
                else:
                    started.setdefault(item_id, 1)
            if kind == 'item.completed' and str(item.get('status') or '').lower() in _CODEX_DENIED:
                denied = True
            for name in _skills_read_by_item(item):
                if name not in fired:
                    fired.append(name)
            if kind == 'item.completed':
                entry = _codex_entry(item)
                if entry:
                    transcript.append(entry)
                if itype == 'agent_message':
                    if item.get('phase') in (None, 'final_answer'):
                        result_text = item.get('text') or ''
                    commentary = item.get('text') or commentary

    # Each start needs its own completion; a completion with no start is one call.
    calls = {i: max(started.get(i, 0), completed.get(i, 0)) for i in order}
    wrappers = [i for i in order if types[i] == 'tool_call']
    tool_calls = sum(calls[i] for i in (wrappers or order))
    if not result_text:
        result_text = commentary

    if error:
        reason = REASON_CLI_ERROR
    elif terminal is None:
        reason = REASON_NO_RESULT
    elif denied:
        reason = REASON_PERMISSION_DENIED
    elif any(started.get(i, 0) > completed.get(i, 0) for i in order):
        reason = REASON_UNANSWERED
    else:
        return _result(fired, True, '', tool_calls, result_text, transcript)
    return _result(fired, False, reason, tool_calls, result_text, transcript)
