#!/usr/bin/env python3
"""Frontmatter linter for SKILL.md files in the skills catalog."""

import json
import os
import re
import sys
import glob

_KEY = r'([A-Za-z0-9][A-Za-z0-9_-]*)'
_TOP_LINE = re.compile(r'^' + _KEY + r':(?: (.*))?$')
_META_LINE = re.compile(r'^  ' + _KEY + r': (.*)$')

# CAT-27: characters a reviewer cannot see in a diff or rendered Markdown, but
# an agent reading the served text does: zero-width and bidi controls, word
# joiners and invisible operators, the byte order mark, the soft hyphen, the
# Mongolian vowel separator and the Unicode tag block (which can spell out
# ASCII text invisibly).
_INVISIBLE = re.compile(
    '[\u00ad\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff'
    '\U000e0000-\U000e007f]')
# CAT-28: a privileged value is one plain, double-quoted or single-quoted
# scalar of printable ASCII on one line, with no escapes. Plain: starts with
# a letter, digit, `_` or `(`, has no `: `, no trailing space or colon, no
# `#`, quote or flow indicator. Stricter than YAML on purpose: anything this
# accepts reads the same in YAML and in this linter.
_SIMPLE_SCALAR = re.compile(
    r'^(?:[A-Za-z0-9_(](?:[A-Za-z0-9_()*,./=@+ -]|:(?=[^ ]))*(?<![ :])'
    r'|"[ !#-\[\]-~]*"'
    r"|'[ -&(-~]*')$")
_LINE_BREAK = re.compile(r'\r\n|\r|\n')
_SCALAR_RULE = 'must be one plain or quoted scalar of printable ASCII on a single line'
_MARKDOWN_EXT = ('.md', '.markdown', '.mdown', '.mkd', '.mkdn', '.mdwn',
                 '.mdtxt', '.mdtext', '.mkdown', '.ronn', '.rmd', '.qmd')

# EVL-1: when True, every skill under skills/ needs evals.json with at least
# EVALS_MIN_POSITIVE positive and EVALS_MIN_NEGATIVE negative prompts and one
# execution case with at least one expectation. Held skills never need one.
EVALS_REQUIRED = False
EVALS_FILE = 'evals.json'
EVALS_MIN_POSITIVE = 3
EVALS_MIN_NEGATIVE = 3


def parse_frontmatter(text):
    """Parse SKILL.md frontmatter and body.

    Returns:
        (dict, body): frontmatter dict and body text

    Raises:
        ValueError: if fences or parsing fails
    """
    lines = text.split('\n')

    if not lines or lines[0] != '---':
        raise ValueError('First line must be exactly "---"')

    # Find closing fence
    fence_end = None
    for i in range(1, len(lines)):
        if lines[i] == '---':
            fence_end = i
            break

    if fence_end is None:
        raise ValueError('Closing --- fence not found')

    # Parse frontmatter
    frontmatter_lines = lines[1:fence_end]
    body = '\n'.join(lines[fence_end + 1:])

    frontmatter = {}
    i = 0
    while i < len(frontmatter_lines):
        line = frontmatter_lines[i]

        # Skip blank lines
        if not line.strip():
            i += 1
            continue

        # Check for metadata map start
        if line == 'metadata:' or line.startswith('metadata: '):
            # Check if value is empty (starts a map)
            rest = line[len('metadata:'):].strip()
            if rest:
                raise ValueError('metadata must have empty value to start map')

            if 'metadata' in frontmatter:
                raise ValueError('Duplicate frontmatter key: metadata')
            # Parse metadata pairs
            metadata = {}
            i += 1
            while i < len(frontmatter_lines):
                meta_line = frontmatter_lines[i]

                if not meta_line.strip():
                    i += 1
                    continue

                if not meta_line.startswith('  '):
                    break

                # Exactly a two-space indent and `key: value`; anything else
                # is outside the supported subset.
                m = _META_LINE.match(meta_line)
                if not m:
                    raise ValueError(f'Invalid metadata line: {meta_line}')

                if m.group(1) in metadata:
                    raise ValueError(f'Duplicate metadata key: {m.group(1)}')
                metadata[m.group(1)] = parse_scalar(m.group(2))
                i += 1

            frontmatter['metadata'] = metadata
            continue

        # Parse top-level key: value (no indent, `key: value` or bare `key:`)
        m = _TOP_LINE.match(line)
        if not m:
            raise ValueError(f'Invalid frontmatter line: {line}')

        key = m.group(1)
        value = m.group(2) or ''
        if key in frontmatter:
            raise ValueError(f'Duplicate frontmatter key: {key}')

        # Check for block scalar indicators
        if value.strip() in ('>', '>-', '|', '|-'):
            # Block scalar: collect indented lines
            indicator = value.strip()
            scalar_lines = []
            i += 1
            while i < len(frontmatter_lines):
                scalar_line = frontmatter_lines[i]
                if scalar_line and not scalar_line.startswith('  '):
                    break
                if scalar_line.startswith('  '):
                    scalar_lines.append(scalar_line[2:])
                elif not scalar_line.strip():
                    scalar_lines.append('')
                i += 1

            # Process based on indicator
            if indicator in ('>', '>-'):
                # Fold: join with spaces, strip trailing if '-'
                result = ' '.join(line for line in scalar_lines if line.strip())
                if indicator == '>':
                    result += '\n'
            else:  # | or |-
                # Join with newlines, strip trailing if '-'
                result = '\n'.join(scalar_lines)
                if indicator == '|':
                    result += '\n'

            frontmatter[key] = result
            continue

        # Parse scalar value
        parsed_value = parse_scalar(value)
        frontmatter[key] = parsed_value
        i += 1

    return frontmatter, body


def parse_scalar(value):
    """Parse a scalar value (quoted, plain, or type-coerced)."""
    value = value.strip()

    if not value:
        return ''

    # Double-quoted
    if value.startswith('"') and value.endswith('"'):
        inner = value[1:-1]
        inner = inner.replace('\\\"', '"')
        inner = inner.replace('\\\\', '\\')
        return inner

    # Single-quoted
    if value.startswith("'") and value.endswith("'"):
        inner = value[1:-1]
        inner = inner.replace("''", "'")
        return inner

    # Plain: try type coercion
    # Integer
    if re.match(r'^[-+]?[0-9]+$', value):
        return int(value)

    # Float
    if re.match(r'^[-+]?[0-9]*\.[0-9]+$', value) or re.match(r'^[-+]?[0-9]+\.[0-9]*$', value):
        return float(value)

    # Boolean
    if value.lower() in ('true', 'false'):
        return value.lower() == 'true'

    # Null
    if value.lower() in ('null', '~'):
        return None

    # String
    return value


def load_schema(schema_path=None):
    """Load the frontmatter schema."""
    if schema_path is None:
        schema_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            '..',
            'schema',
            'frontmatter.schema.json'
        )

    with open(schema_path, encoding='utf-8') as f:
        return json.load(f)


def load_evals_schema(schema_path=None):
    """Load the evals.json schema (EVL-1)."""
    if schema_path is None:
        schema_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            '..', 'schema', 'evals.schema.json')
    with open(schema_path, encoding='utf-8') as f:
        return json.load(f)


_JSON_TYPES = {
    'object': lambda v: isinstance(v, dict),
    'array': lambda v: isinstance(v, list),
    'string': lambda v: isinstance(v, str),
    'integer': lambda v: isinstance(v, int) and not isinstance(v, bool),
    'boolean': lambda v: isinstance(v, bool),
}


def _schema_errors(value, schema, root, where):
    """Validate value against the JSON Schema subset evals.schema.json uses.

    Supports $ref (local), type, const, required, properties,
    additionalProperties false, items, minItems, uniqueItems, minLength,
    maxLength and pattern. Yields 'where: problem' strings.
    """
    ref = schema.get('$ref')
    if ref:
        node = root
        for part in ref.lstrip('#/').split('/'):
            node = node[part]
        schema = node
    if 'const' in schema and (value != schema['const']
                              or type(value) is not type(schema['const'])):
        yield f'{where}: must be {json.dumps(schema["const"])}'
        return
    kind = schema.get('type')
    if kind and not _JSON_TYPES[kind](value):
        yield f'{where}: must be {"an" if kind[0] in "aeiou" else "a"} {kind}'
        return
    if isinstance(value, dict):
        for key in schema.get('required', []):
            if key not in value:
                yield f'{where}: missing "{key}"'
        props = schema.get('properties', {})
        for key, item in value.items():
            if key in props:
                yield from _schema_errors(item, props[key], root, f'{where}.{key}')
            elif schema.get('additionalProperties') is False:
                yield f'{where}: unknown key "{key}"'
    elif isinstance(value, list):
        if len(value) < schema.get('minItems', 0):
            yield f'{where}: needs at least {schema["minItems"]} items'
        if schema.get('uniqueItems'):
            seen = []
            for item in value:
                if item in seen:
                    yield f'{where}: duplicate item {json.dumps(item)}'
                seen.append(item)
        if 'items' in schema:
            for i, item in enumerate(value):
                yield from _schema_errors(item, schema['items'], root, f'{where}[{i}]')
    elif isinstance(value, str):
        if len(value) < schema.get('minLength', 0):
            yield f'{where}: is empty' if schema['minLength'] == 1 else \
                f'{where}: is shorter than {schema["minLength"]} characters'
        if 'maxLength' in schema and len(value) > schema['maxLength']:
            yield f'{where}: is longer than {schema["maxLength"]} characters'
        if 'pattern' in schema and not _pattern_matches(schema['pattern'], value):
            yield f'{where}: does not match {schema["pattern"]}'


def _pattern_matches(pattern, value):
    """JSON Schema pattern match: in ECMA regex `$` matches only at the end.

    Python's `$` also matches before a trailing newline, so "p1\\n" would pass
    `^p[0-9]+$`; a match ending in `$` must reach the end of the value.
    """
    m = re.search(pattern, value)
    return bool(m) and (not pattern.endswith('$') or m.end() == len(value))


def _no_duplicate_keys(pairs):
    keys = [k for k, _ in pairs]
    for k in keys:
        if keys.count(k) > 1:
            raise ValueError(f'duplicate key "{k}"')
    return dict(pairs)


def check_evals(skill_dir, held=False, required=None, schema=None):
    """EVL-1: validate a skill's evals.json.

    A file that exists is always checked against schema/evals.schema.json,
    plus unique ids and an existing evals/<fixture> folder. When `required`
    (default EVALS_REQUIRED) is true, a skill outside .held/ must have the
    file and meet EVL-1's counts. Findings read 'evals: <file>: <problem>'.
    """
    if required is None:
        required = EVALS_REQUIRED
    must = required and not held
    path = os.path.join(skill_dir, EVALS_FILE)
    if os.path.islink(path) or (os.path.exists(path) and not os.path.isfile(path)):
        return [f'evals: {EVALS_FILE}: must be a regular file']
    if not os.path.isfile(path):
        return ['evals: missing'] if must else []
    prefix = f'evals: {EVALS_FILE}'
    try:
        with open(path, encoding='utf-8') as f:
            doc = json.load(f, object_pairs_hook=_no_duplicate_keys)
    except UnicodeDecodeError:
        return [f'{prefix}: is not valid UTF-8']
    except json.JSONDecodeError as e:
        return [f'{prefix}: invalid JSON at line {e.lineno} column {e.colno}']
    except ValueError as e:
        return [f'{prefix}: {e}']
    if schema is None:
        schema = load_evals_schema()
    findings = [f'{prefix}: {p}' for p in _schema_errors(doc, schema, schema, '$')]
    if not isinstance(doc, dict):
        return findings
    cases = {k: v if isinstance(v, list) else []
             for k, v in ((s, doc.get(s)) for s in ('positive', 'negative', 'execution'))}
    seen = set()
    for section, items in cases.items():
        for i, case in enumerate(items):
            if not isinstance(case, dict):
                continue
            case_id = case.get('id')
            if isinstance(case_id, str):
                if case_id in seen:
                    findings.append(f'{prefix}: $.{section}[{i}].id: duplicate id "{case_id}"')
                seen.add(case_id)
            prompt = case.get('prompt')
            if isinstance(prompt, str) and prompt and not prompt.strip():
                findings.append(f'{prefix}: $.{section}[{i}].prompt: is blank')
            fixture = case.get('fixture')
            if (section == 'execution' and isinstance(fixture, str) and fixture != 'none'
                    and re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_-]*', fixture)):
                fdir = os.path.join(skill_dir, 'evals', fixture)
                if os.path.islink(fdir) or not os.path.isdir(fdir):
                    findings.append(
                        f'{prefix}: $.{section}[{i}].fixture: evals/{fixture} is not a folder')
    if must:
        if len(cases['positive']) < EVALS_MIN_POSITIVE:
            findings.append(f'{prefix}: needs at least {EVALS_MIN_POSITIVE} positive prompts '
                            f'(has {len(cases["positive"])})')
        if len(cases['negative']) < EVALS_MIN_NEGATIVE:
            findings.append(f'{prefix}: needs at least {EVALS_MIN_NEGATIVE} negative prompts '
                            f'(has {len(cases["negative"])})')
        if not any(isinstance(c, dict) and isinstance(c.get('expectations'), list)
                   and c['expectations'] for c in cases['execution']):
            findings.append(f'{prefix}: needs at least 1 execution case with an expectation')
    return findings


def _visible(message):
    """Show each invisible character in a finding as its code point (CAT-27)."""
    return _INVISIBLE.sub(lambda m: f'<U+{ord(m.group()):04X}>', message)


def check_text_files(skill_dir):
    """CAT-27: scan every regular file in a skill folder.

    Rejects invisible and bidi characters in any text file, a file that is
    neither binary (holds a NUL byte) nor valid UTF-8, and an HTML comment
    anywhere in a Markdown file. Code fences are not exempt: telling a fence
    from text the way every renderer does is error-prone, so the check fails
    closed. Findings name the file, line and
    code point, never the surrounding text. Symlinks are not followed (CAT-26
    rejects them).
    """
    findings = []
    for root, dirs, files in os.walk(skill_dir):
        dirs.sort()
        for fname in sorted(files):
            path = os.path.join(root, fname)
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            rel = os.path.relpath(path, skill_dir).replace(os.sep, '/')
            with open(path, 'rb') as f:
                data = f.read()
            if b'\0' in data:
                continue
            try:
                text = data.decode('utf-8')
            except UnicodeDecodeError:
                findings.append(f'CAT-27: {rel} is not valid UTF-8')
                continue
            lines = _LINE_BREAK.split(text)
            for number, line in enumerate(lines, 1):
                for ch in sorted(set(_INVISIBLE.findall(line))):
                    findings.append(
                        f'CAT-27: {rel}:{number}: invisible or bidi character U+{ord(ch):04X}')
            if fname.lower().endswith(_MARKDOWN_EXT):
                for number, line in enumerate(lines, 1):
                    if '<!--' in line:
                        findings.append(f'CAT-27: {rel}:{number}: HTML comment')
    return findings


def check_privileged_keys(text, frontmatter, schema):
    """CAT-28: a privileged key needs an exact entry in main's allowlist.

    `allowed-tools` pre-approves tools and `hooks` and `shell` run commands,
    so each is accepted only when `x-privileged-allowlist` in the schema maps
    the skill's name to that key with the same value, compared as written on
    its single frontmatter line (quotes and spaces included). The value must
    be a plain or quoted scalar: a block scalar spans lines this comparison
    does not see, and a flow collection, tag, anchor or alias can make YAML
    read the same text differently (an alias pulls in another key's value).
    The gate runs main's linter and schema, so a PR cannot grant itself an
    entry.
    """
    findings = []
    lines = text.split('\n')
    end = lines.index('---', 1) if '---' in lines[1:] else len(lines)
    raw = {}
    for line in lines[1:end]:
        m = _TOP_LINE.match(line)
        if m and m.group(1) not in raw:
            raw[m.group(1)] = m.group(2) or ''
    name = frontmatter.get('name')
    allow = schema.get('x-privileged-allowlist', {})
    granted = allow.get(name, {}) if isinstance(name, str) else {}
    for key in schema.get('x-privileged-keys', []):
        if key not in raw:
            continue
        value = raw[key]
        if not _SIMPLE_SCALAR.match(value):
            findings.append(f'CAT-28: key "{key}" {_SCALAR_RULE}')
        elif key not in granted:
            findings.append(f'CAT-28: key "{key}" needs an entry in x-privileged-allowlist')
        elif granted[key] != value:
            findings.append(f'CAT-28: key "{key}" does not match its x-privileged-allowlist entry')
    return findings


def check_plain_scalars(text, skip=()):
    """CAT-4: a plain scalar must read as one string in YAML.

    parse_frontmatter is a lenient subset and accepts `key: a: b`, but YAML
    (and the MCP server's frontmatter reader) rejects `: ` inside a plain
    value or a trailing `:`, and reads ` #` onward as a comment (issue #125
    shipped such a description). Quoted values and block scalars are
    skipped; quote the value to fix a finding. Top-level keys in `skip`
    (the CAT-28 privileged keys, which check_privileged_keys holds to a
    stricter rule) are not checked here, so a value is reported once.
    """
    findings = []
    lines = text.split('\n')
    end = lines.index('---', 1) if '---' in lines[1:] else len(lines)
    in_block = False
    for line in lines[1:end]:
        if in_block and (not line.strip() or line.startswith('  ')):
            continue
        in_block = False
        m = _TOP_LINE.match(line)
        label = 'key'
        if m and (m.group(2) or '').strip() in ('>', '>-', '|', '|-'):
            in_block = True
            continue
        if m and m.group(1) in skip:
            continue
        if not m:
            m = _META_LINE.match(line)
            label = 'metadata key'
        if not m:
            continue
        value = (m.group(2) or '').strip()
        if not value or value in ('>', '>-', '|', '|-'):
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
            continue
        if (': ' in value or value.endswith(':') or ' #' in value
                or '\t#' in value or value.startswith('#')):
            findings.append(
                f'CAT-4: {label} "{m.group(1)}" is a plain scalar YAML would '
                f'not read as one string (": " or " #" inside it); quote the value')
    return findings


def lint_skill(skill_dir, schema=None):
    """Lint a single skill directory.

    Returns:
        list[str]: List of findings as 'CAT-N: message'
    """
    if schema is None:
        try:
            schema = load_schema()
        except Exception:
            return ['CAT-4: Could not load schema']

    skill_file = os.path.join(skill_dir, 'SKILL.md')

    # Check file exists
    if not os.path.isfile(skill_file):
        return ['CAT-4: SKILL.md is missing']

    text_findings = check_text_files(skill_dir)

    # Parse frontmatter
    try:
        with open(skill_file, encoding='utf-8') as f:
            text = f.read()
        frontmatter, body = parse_frontmatter(text)
    except UnicodeDecodeError:
        return [_visible(f) for f in text_findings] or ['CAT-27: SKILL.md is not valid UTF-8']
    except ValueError as e:
        # The parser error quotes the line (CAT-27: no raw invisible text).
        return [_visible(f) for f in [f'CAT-4: {e}'] + text_findings]

    findings = []

    # CAT-2: name validation
    name = frontmatter.get('name')
    if not isinstance(name, str):
        findings.append('CAT-2: name must be a string')
    elif not re.match(r'^[a-z0-9]+(-[a-z0-9]+)*$', name):
        findings.append('CAT-2: name does not match ^[a-z0-9]+(-[a-z0-9]+)*$')
    elif len(name) > 64:
        findings.append('CAT-2: name exceeds 64 characters')
    else:
        # Check folder name matches
        folder_name = os.path.basename(os.path.abspath(skill_dir))
        if folder_name != name:
            findings.append(f'CAT-2: folder name "{folder_name}" does not match name "{name}"')

    # CAT-3: description validation
    desc = frontmatter.get('description')
    if not isinstance(desc, str):
        findings.append('CAT-3: description must be a string')
    elif not desc.strip():
        findings.append('CAT-3: description is empty')
    elif len(desc) > 1024:
        findings.append('CAT-3: description exceeds 1024 characters')
    elif not re.search(r'\bUse (when|after|before|for)\b', desc):
        findings.append('CAT-3: description does not contain "Use when/after/before/for"')

    # CAT-4: top-level keys validation
    metadata = frontmatter.get('metadata')
    if metadata is None:
        findings.append('CAT-4: metadata is missing')
    elif not isinstance(metadata, dict):
        findings.append('CAT-4: metadata must be a dict')
    # Check for disallowed top-level keys whether or not metadata parsed
    catalog_targets = metadata.get('catalog-targets') if isinstance(metadata, dict) else None
    for key in frontmatter:
        if key not in schema['properties']:
            # Check if it's in x-claude-only and catalog-targets is 'claude'
            if key not in schema['x-claude-only']:
                findings.append(f'CAT-4: unknown key "{key}"')
            elif catalog_targets != 'claude':
                findings.append(f'CAT-4: key "{key}" requires catalog-targets to be "claude"')

    # CAT-28: allowed-tools, hooks and shell need an allowlist entry
    findings.extend(check_privileged_keys(text, frontmatter, schema))
    findings.extend(check_plain_scalars(text, schema.get('x-privileged-keys', [])))

    # CAT-5: metadata validation
    if isinstance(metadata, dict):
        # Check required keys
        required_keys = schema['properties']['metadata']['required']
        for req_key in required_keys:
            if req_key not in metadata:
                findings.append(f'CAT-5: required metadata key "{req_key}" is missing')
        # Every metadata value must be a string, required or not
        for meta_key, value in metadata.items():
            if not isinstance(value, str):
                findings.append(f'CAT-5: metadata key "{meta_key}" must be a string, got {type(value).__name__}')

        # Validate specific metadata values
        if 'catalog-version' in metadata:
            val = metadata['catalog-version']
            if isinstance(val, str) and not re.match(r'^[0-9]+\.[0-9]+\.[0-9]+$', val):
                findings.append(f'CAT-5: catalog-version must match X.Y.Z pattern')

        if 'catalog-last-verified' in metadata:
            val = metadata['catalog-last-verified']
            if isinstance(val, str) and not re.match(r'^[0-9]{4}-[0-9]{2}-[0-9]{2}$', val):
                findings.append(f'CAT-5: catalog-last-verified must match YYYY-MM-DD pattern')

    # CAT-6: promoted source validation (only when catalog-provenance == 'promoted')
    if isinstance(metadata, dict) and metadata.get('catalog-provenance') == 'promoted':
        source = metadata.get('catalog-source')
        source_sha = metadata.get('catalog-source-sha')
        source_license = metadata.get('catalog-source-license')

        # Check source URL starts with https://
        if not isinstance(source, str) or not source.startswith('https://'):
            findings.append('CAT-6: catalog-source must be https:// URL when promoted')

        # Check SHA is 40 hex chars
        if not isinstance(source_sha, str) or not re.match(r'^[0-9a-f]{40}$', source_sha):
            findings.append('CAT-6: catalog-source-sha must be 40 hex characters when promoted')

        # Check license is in allowlist
        if source_license not in schema['x-license-allowlist']:
            findings.append('CAT-6: catalog-source-license not in allowed list when promoted')

        # Check LICENSE file exists
        if not os.path.isfile(os.path.join(skill_dir, 'LICENSE')):
            findings.append('CAT-6: LICENSE file missing when promoted')

    # CAT-7: body validation
    # Line count
    lines = text.splitlines()
    if len(lines) > 500:
        findings.append('CAT-7: file exceeds 500 lines')

    # Check for template syntax
    if '{{' in text:
        findings.append('CAT-7: file contains template syntax {{')

    # Check file references
    # Collect markdown link targets and backticked paths
    references = set()

    # Markdown links: ](...)
    for match in re.finditer(r'\]\(([^\s)]+)', text):
        target = match.group(1)
        # Remove fragment
        if '#' in target:
            target = target.split('#')[0]
        # Skip URL schemes
        if re.match(r'^[A-Za-z][A-Za-z0-9+.-]*:', target):
            continue
        # Skip anchors (empty after removing the fragment) and absolute paths
        if not target or target.startswith('/'):
            continue
        references.add(target)

    # Backticked paths
    for match in re.finditer(r'`((?:references|scripts|assets|examples)/[^`\s]+)`', text):
        references.add(match.group(1))

    # Validate references
    for ref in references:
        ref_path = os.path.realpath(os.path.join(skill_dir, ref))
        skill_real = os.path.realpath(skill_dir)

        # Check file exists
        if not os.path.isfile(ref_path):
            findings.append(f'CAT-7: reference "{ref}" does not resolve to a file')
        else:
            # Check path is within skill directory
            try:
                common = os.path.commonpath([ref_path, skill_real])
                if common != skill_real:
                    findings.append(f'CAT-7: reference "{ref}" is outside skill directory')
            except ValueError:
                findings.append(f'CAT-7: reference "{ref}" is outside skill directory')

    # CAT-14: changelog validation
    # Find last ## heading (ignoring code fences)
    in_fence = False
    last_changelog_line = None
    for i, line in enumerate(lines):
        if line.startswith('```'):
            in_fence = not in_fence
        elif not in_fence and line.lstrip().startswith('## '):
            last_changelog_line = i

    if last_changelog_line is None or lines[last_changelog_line].rstrip() != '## Changelog':
        findings.append('CAT-14: no "## Changelog" heading found')
    else:
        # The section holds a `| Version | Date | Change |` table, and its
        # first data row names the source commit or content hash (SPEC CAT-14).
        section = lines[last_changelog_line + 1:]
        header_re = re.compile(r'^\|\s*Version\s*\|\s*Date\s*\|\s*Change\s*\|\s*$')
        sep_re = re.compile(r'^\|(\s*:?-+:?\s*\|)+\s*$')
        source_re = re.compile(r'at `[0-9a-f]{7,40}`|sha256 `[0-9a-f]{12,64}`')
        header_at = next((j for j, l in enumerate(section) if header_re.match(l.strip())), None)
        if header_at is None:
            findings.append('CAT-14: changelog has no | Version | Date | Change | table')
        else:
            rows = []
            for l in section[header_at + 1:]:
                s = l.strip()
                if not s.startswith('|'):
                    break
                if not sep_re.match(s):
                    rows.append(s)
            if not rows:
                findings.append('CAT-14: changelog table has no rows')
            elif not source_re.search(rows[0]):
                findings.append('CAT-14: first changelog row does not name a source commit or sha256 hash')

    # CAT-22: catalog-consumers validation
    held = os.path.basename(os.path.dirname(os.path.abspath(skill_dir))) == '.held'

    # EVL-1: evals.json format, and presence and counts once required
    findings.extend(check_evals(skill_dir, held=held))

    if isinstance(metadata, dict):
        consumers = metadata.get('catalog-consumers', 'all')

        if consumers not in ('all', 'none'):
            findings.append('CAT-22: catalog-consumers must be "all" or "none"')

        if held and consumers != 'none':
            findings.append('CAT-22: held skills must have catalog-consumers "none"')

        if not held and consumers == 'none':
            findings.append('CAT-22: non-held skills cannot have catalog-consumers "none"')

    # CAT-27: invisible characters and hidden comments in any file. Findings
    # that quote skill text show invisible characters as code points.
    return [_visible(f) for f in findings + text_findings]


def lint_tree(root='.'):
    """Lint all skills in a tree.

    Returns:
        dict: mapping 'skills/<x>' or '.held/<x>' to list of findings
    """
    schema = load_schema()
    results = {}

    # Find all skills
    skills_pattern = os.path.join(root, 'skills', '*', 'SKILL.md')
    held_pattern = os.path.join(root, '.held', '*', 'SKILL.md')

    all_skills = sorted(glob.glob(skills_pattern)) + sorted(glob.glob(held_pattern))

    for skill_file in all_skills:
        skill_dir = os.path.dirname(skill_file)
        rel_path = os.path.relpath(skill_dir, root)
        # Normalize to forward slashes for consistency
        rel_path = rel_path.replace(os.sep, '/')

        findings = lint_skill(skill_dir, schema)
        results[rel_path] = findings

    return results


if __name__ == '__main__':
    root = sys.argv[1] if len(sys.argv) > 1 else '.'

    results = lint_tree(root)

    total_findings = 0
    for key in sorted(results.keys()):
        findings = results[key]
        for finding in findings:
            print(_visible(f'{key}: {finding}'))
            total_findings += 1

    print(f'lint: {len(results)} skills, {total_findings} findings')
    sys.exit(1 if total_findings > 0 else 0)
