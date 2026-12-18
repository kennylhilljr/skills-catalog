#!/usr/bin/env python3
"""The bump plan: PR title and body for one consumer bump (BMP-2).

Requirements: BMP-2, INV-8 (docs/SPEC.md). Contract: docs/DESIGN.md 3.2
(held skills are never delivered), 7.2 (`stale`), 8 (sync and bump flow)
and 10 (versioning).

Library use:

    plan(old_catalog, new_catalog, old_changelogs, new_changelogs, freshness, tag)
        -> {"title", "body", "changed", "added", "removed", "stale", "held_changed"}

`old_catalog` and `new_catalog` are the parsed `catalog.json` of the
consumer's pinned commit and of the tag. Only the `skills` array is
delivered. The `held` array and `zz-canary` never appear in `changed`,
`added`, `removed` or `stale`; a changed held skill is listed only in
`held_changed`, which the body shows under "Held, not delivered".

`old_changelogs` and `new_changelogs` map a skill name to the text of its
`SKILL.md` on that side (a missing name counts as empty text), so the
function reads no files. The changelog lines of a changed skill are the rows
of the new `## Changelog` table that the old table does not have, limited to
versions above the old version and at most the new version when both parse
as semver.

`freshness` is `{"actions": heartbeat or None, "mac": heartbeat or None,
"open": [{"skill", "kind", "url"}]}`, read by the caller from
`freshness/state.json` on `freshness-state` and the open `freshness` issues.
A heartbeat is the dict a freshness half writes (`result`, `end`,
`last_success`); a missing heartbeat prints `unknown`, never `ok`.

`excluded` (optional) holds names that must never be named, for example the
local exclusion list (DESIGN 5.1). Matched as fixed strings in any letter
case, as the CAT-19 check does: a skill whose name holds one is dropped from
every section, and a changelog row or finding that mentions one, or holds
an absolute path or a `tools/scrub.py` finding, prints as withheld.

CLI use, for manual checks:

    python3 tools/bump_plan.py --plan OLD_JSON NEW_JSON [--tag TAG] [--exclude FILE]

prints the body. Changelog text is read from `<path>/SKILL.md` next to each
catalog file when present; freshness prints `unknown`. The exclusion list
is FILE, else $SKILLS_CATALOG_EXCLUDE_FILE, else
~/.config/skills-catalog/exclude.txt when it exists.

Python 3.9+, standard library only. Importing has no side effects.
"""

import argparse
import datetime
import importlib.util
import json
import os
import re
import sys

CANARY = 'zz-canary'
NONE = 'none'
WITHHELD = '(withheld: fails the scrub)'
EXCLUDE_ENV = 'SKILLS_CATALOG_EXCLUDE_FILE'
DEFAULT_EXCLUDE_FILE = os.path.join('~', '.config', 'skills-catalog', 'exclude.txt')
# An absolute path: `/`, a drive letter (`C:\` or `C:/`) or a UNC `\\` at
# the start of a word, followed by a path character. URLs (`https://`) and
# repo-relative paths (`skills/x`) do not match; `~/` paths are allowed, as
# in AGENTS.md.
_ABSOLUTE_PATH = re.compile(
    r'(?<![A-Za-z0-9_.:/~\\-])(?:[A-Za-z]:[/\\]|\\\\|/)[A-Za-z0-9._$-]'
    r'|:/(?!/)[A-Za-z0-9._$-]'      # `path:/x`; `https://` does not match
    r'|(?i:file):/',                # any file URL
)
# A heartbeat time as freshness/state.py writes it (UTC ISO 8601).
_ISO_TIME = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-](?:0\d|1[0-4]):[0-5]\d)')
_HTTPS_URL = re.compile(r'^https://[A-Za-z0-9.-]+(?:/[^\s<>()|]*)?$')

_SEMVER = re.compile(r'^v?(\d+)\.(\d+)\.(\d+)$')
_HEADING = re.compile(r'^#{1,6}\s')
_CHANGELOG_HEADING = re.compile(r'^##\s+Changelog\s*$', re.IGNORECASE)
_SEPARATOR_CELL = re.compile(r'^:?-{3,}:?$')


def _semver(text):
    match = _SEMVER.match(str(text or '').strip())
    return tuple(int(part) for part in match.groups()) if match else None


def _split_row(line):
    """Cells of one Markdown table row; `\\|` inside a cell stays in the cell."""
    body = line.strip()
    if body.startswith('|'):
        body = body[1:]
    if body.endswith('|') and not body.endswith('\\|'):
        body = body[:-1]
    cells, current, escaped = [], [], False
    for char in body:
        if escaped:
            current.append(char)
            escaped = False
        elif char == '\\':
            current.append(char)
            escaped = True
        elif char == '|':
            cells.append(''.join(current).strip())
            current = []
        else:
            current.append(char)
    cells.append(''.join(current).strip())
    return cells


def changelog_rows(text):
    """The rows of the `## Changelog` table of a SKILL.md text, as (version, date, change)."""
    rows = []
    in_section = False
    in_fence = False
    for line in (text or '').splitlines():
        stripped = line.strip()
        if stripped.startswith('```') or stripped.startswith('~~~'):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if _CHANGELOG_HEADING.match(stripped):
            in_section = True
            continue
        if in_section and _HEADING.match(stripped):
            break
        if not in_section or not stripped.startswith('|'):
            continue
        cells = _split_row(stripped)
        if len(cells) < 3:
            continue
        if all(_SEPARATOR_CELL.match(cell) for cell in cells if cell):
            continue
        if cells[0].lower() == 'version':
            continue
        rows.append((cells[0], cells[1], ' | '.join(cells[2:])))
    return rows


def new_changelog_rows(old_text, new_text, old_version, new_version):
    """Changelog rows of the new text added since `old_version`, oldest first."""
    old_rows = set(changelog_rows(old_text))
    low, high = _semver(old_version), _semver(new_version)
    picked = []
    for row in changelog_rows(new_text):
        if row in old_rows:
            continue
        version = _semver(row[0])
        if low is not None and high is not None:
            # Both ends are semver: keep only rows in (old, new].
            if version is None or not low < version <= high:
                continue
        picked.append(row)
    return picked


def _entries(catalog, key):
    out = {}
    for entry in (catalog or {}).get(key) or []:
        name = entry.get('name')
        if isinstance(name, str) and name:
            out[name] = entry
    return out


def _files_differ(old_entry, new_entry):
    return (old_entry.get('files') or {}) != (new_entry.get('files') or {})


def _cell(text):
    """One Markdown table cell: no line breaks, pipes escaped."""
    flat = ' '.join(str(text).split())
    return re.sub(r'(?<!\\)\|', r'\\|', flat)


def _load_scrub():
    """tools/scrub.py, which has no side effects on import, like any import."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'scrub.py')
    spec = importlib.util.spec_from_file_location('catalog_scrub_for_bump_plan', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_scrub = _load_scrub()


def _mentions(text, needles):
    """True when text holds any needle as a fixed string in any letter case, as the CAT-19 check matches."""
    low = str(text).lower()
    return any(needle in low for needle in needles)


def _safe(text, needles):
    """`text`, or WITHHELD when it holds an absolute path, a hidden name or a scrub finding.

    Changelog rows and freshness findings are free text from the catalog and
    the state branch; the body must never carry a path, an excluded skill
    name or anything `tools/scrub.py` flags.
    """
    text = str(text)
    if _ABSOLUTE_PATH.search(text) or _mentions(text, needles) or _scrub.scan_text(text, 'bump-body.md'):
        return WITHHELD
    return text


def _finding_text(item):
    kind = ' '.join(str(item.get('kind') or 'unknown').split())
    url = str(item.get('url') or '').strip()
    if not url:
        return kind
    if not _HTTPS_URL.match(url):
        return '%s %s' % (kind, WITHHELD)
    return '%s %s' % (kind, url)


def _heartbeat_line(half, beat):
    if not isinstance(beat, dict):
        return '- %s: unknown' % half
    result = beat.get('result')
    when = _time(beat.get('end')) or _time(beat.get('start'))
    if result not in ('ok', 'failed') or not when:
        return '- %s: unknown' % half
    line = '- %s: %s at %s' % (half, result, when)
    if result != 'ok':
        line += ', last success %s' % (_time(beat.get('last_success')) or 'unknown')
    return line


def _time(value):
    """value when it is an ISO 8601 time, else None, so the body never echoes other text."""
    if not isinstance(value, str) or not _ISO_TIME.fullmatch(value):
        return None
    try:
        datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    return value


def _changed_item(name, old_entry, new_entry, old_changelogs, new_changelogs, needles):
    old_version = old_entry.get('version')
    new_version = new_entry.get('version')
    rows = new_changelog_rows((old_changelogs or {}).get(name, ''), (new_changelogs or {}).get(name, ''),
                              old_version, new_version)
    return {
        'name': name,
        'old_version': old_version,
        'new_version': new_version,
        'changelog': [_safe('%s: %s' % (version, change), needles) for version, _date, change in rows],
    }


def plan(old_catalog, new_catalog, old_changelogs, new_changelogs, freshness, tag, excluded=()):
    """The bump PR title, body and the lists it is built from (BMP-2)."""
    needles = sorted({CANARY} | {str(name).strip().lower() for name in excluded or () if str(name).strip()})

    def hidden(name):
        return _mentions(name, needles)

    old_held = _entries(old_catalog, 'held')
    new_held = _entries(new_catalog, 'held')
    # Delivered on a side: in its `skills` array and held on neither the
    # tag's side nor (for the old side) its own. A skill promoted from held
    # to delivered is therefore added; one demoted to held is a held change.
    old_skills = {n: e for n, e in _entries(old_catalog, 'skills').items()
                  if not hidden(n) and n not in old_held and n not in new_held}
    new_skills = {n: e for n, e in _entries(new_catalog, 'skills').items()
                  if not hidden(n) and n not in new_held}

    changed = [
        _changed_item(name, old_skills[name], new_skills[name], old_changelogs, new_changelogs, needles)
        for name in sorted(set(old_skills) & set(new_skills))
        if _files_differ(old_skills[name], new_skills[name])
    ]
    added = sorted(set(new_skills) - set(old_skills))
    removed = sorted(set(old_skills) - set(new_skills))
    stale = sorted(name for name, entry in new_skills.items() if entry.get('stale') is True)

    # A skill that moves between `skills` and `held` is a held change: it is
    # named only here, with the version it had on the other side.
    old_all = dict(_entries(old_catalog, 'skills'), **old_held)
    new_all = dict(_entries(new_catalog, 'skills'), **new_held)
    held_changed = []
    for name in sorted(n for n in set(old_held) | set(new_held) if not hidden(n) and n not in new_skills):
        old_entry, new_entry = old_all.get(name), new_all.get(name)
        if old_entry is None and new_entry is None:
            continue
        if old_entry is not None and new_entry is not None and not _files_differ(old_entry, new_entry):
            continue
        held_changed.append({
            'name': name,
            'old_version': old_entry.get('version') if old_entry else None,
            'new_version': new_entry.get('version') if new_entry else None,
        })

    freshness = freshness or {}
    open_findings = sorted(
        (item for item in freshness.get('open') or []
         if isinstance(item, dict) and item.get('skill') in new_skills),
        key=lambda item: (item.get('skill'), str(item.get('kind')), str(item.get('url'))),
    )

    title = 'skills: bump shared to %s' % tag
    lines = ['## Changed skills', '']
    if changed:
        lines += ['| Skill | Old | New | Changelog |', '| --- | --- | --- | --- |']
        for item in changed:
            log = '<br>'.join(_cell(line) for line in item['changelog']) or NONE
            lines.append('| %s | %s | %s | %s |' % (_cell(item['name']), _cell(item['old_version']),
                                                    _cell(item['new_version']), log))
    else:
        lines.append(NONE)
    for heading, names in (('Added', added), ('Removed', removed), ('Stale', stale)):
        lines += ['', '## %s' % heading, '']
        lines += ['- %s' % name for name in names] if names else [NONE]
    lines += ['', '## Freshness of %s' % tag, '',
              _heartbeat_line('actions', freshness.get('actions')),
              _heartbeat_line('mac', freshness.get('mac')),
              '', 'Open findings:', '']
    if open_findings:
        lines += ['- %s: %s' % (item['skill'], _safe(_finding_text(item), needles)) for item in open_findings]
    else:
        lines.append(NONE)
    lines += ['', '## Held, not delivered', '']
    if held_changed:
        lines += ['- %s: %s to %s' % (item['name'], item['old_version'] or NONE, item['new_version'] or NONE)
                  for item in held_changed]
    else:
        lines.append(NONE)

    return {
        'title': title,
        'body': '\n'.join(lines) + '\n',
        'changed': changed,
        'added': added,
        'removed': removed,
        'stale': stale,
        'held_changed': held_changed,
    }


def _read_changelogs(catalog, base, excluded):
    """{name: SKILL.md text} for entries whose folder is inside `base`; others and unreadable files are skipped."""
    needles = [str(name).strip().lower() for name in excluded if str(name).strip()]
    root = os.path.realpath(base)
    texts = {}
    for key in ('skills', 'held'):
        for entry in catalog.get(key) or []:
            rel = entry.get('path')
            name = entry.get('name')
            if not isinstance(rel, str) or not isinstance(name, str) or _mentions(name, needles):
                continue
            try:
                path = os.path.realpath(os.path.join(root, rel, 'SKILL.md'))
                if os.path.commonpath([root, path]) != root or not os.path.isfile(path):
                    continue
                with open(path, encoding='utf-8') as handle:
                    texts[name] = handle.read()
            except (OSError, ValueError):  # UnicodeDecodeError is a ValueError
                continue
    return texts


def read_exclusions(path=None):
    """Names from the exclusion list (DESIGN 5.1): one per line, `#` comments; [] when the default is missing."""
    if path is None:
        path = os.environ.get(EXCLUDE_ENV) or DEFAULT_EXCLUDE_FILE
        if not os.path.exists(os.path.expanduser(path)):
            return []
    names = []
    with open(os.path.expanduser(path), encoding='utf-8') as handle:
        for raw in handle:
            name = raw.split('#', 1)[0].strip()
            if name:
                names.append(name)
    return names


def main(argv=None):
    parser = argparse.ArgumentParser(description='Print the bump PR body for two catalog.json files (BMP-2).')
    parser.add_argument('--plan', nargs=2, metavar=('OLD_JSON', 'NEW_JSON'), required=True)
    parser.add_argument('--tag', default='<tag>', help='the new catalog tag (default: <tag>)')
    parser.add_argument('--exclude', metavar='FILE',
                        help='exclusion list (default: $%s, else %s when it exists)' % (EXCLUDE_ENV, DEFAULT_EXCLUDE_FILE))
    args = parser.parse_args(argv)
    try:
        excluded = read_exclusions(args.exclude)
    except (OSError, UnicodeDecodeError):
        print('bump_plan: cannot read the exclusion list', file=sys.stderr)
        return 2
    catalogs = []
    try:
        for path in args.plan:
            with open(path, encoding='utf-8') as handle:
                catalogs.append(json.load(handle))
    except (OSError, ValueError) as err:
        print('bump_plan: cannot read catalog: %s' % err.__class__.__name__, file=sys.stderr)
        return 2
    changelogs = [_read_changelogs(cat, os.path.dirname(os.path.abspath(path)), excluded)
                  for cat, path in zip(catalogs, args.plan)]
    result = plan(catalogs[0], catalogs[1], changelogs[0], changelogs[1], None, args.tag, excluded)
    sys.stdout.write(result['body'])
    return 0


if __name__ == '__main__':
    sys.exit(main())
