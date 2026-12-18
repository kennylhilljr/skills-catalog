#!/usr/bin/env python3
"""Move one consumer checkout to a catalog tag, locally (BMP-1, INV-8).

The local half of a bump PR (DESIGN 8, step 2). In an existing consumer clone
that holds the catalog as a submodule at `.agents/skills/shared`, `update()`:

1. runs the submodule check (DESIGN 4.2): `.gitmodules` maps that path to
   exactly the catalog URL, the submodule is initialized and its checkout is
   the pinned gitlink. Otherwise it stops with `submodule URL not allowed` or
   `shared skills missing`. The consumer must also be clean;
2. fetches only that tag into the submodule with
   `-c protocol.file.allow=never -c protocol.ext.allow=never` and
   `--depth 1`, and checks out its commit (detached);
3. runs the tag's own `tools/link-consumer` from the submodule (write mode,
   then `--check`), never the caller's copy (DESIGN 4.3);
4. stages the gitlink and `.claude/skills/`, then verifies the change set:
   every changed path is `.agents/skills/shared` or a link
   `.claude/skills/<name>` for a delivered name in the tag's `catalog.json`,
   or a removed link for a name no longer delivered. Anything else, a link
   into `.held/`, a `zz-canary` link or a real file under a shared name
   stops the run with `bump change set too wide: <path>` (INV-8).

The consumer must be clean before the run (no staged, unstaged or untracked
change), so on any error it is put back exactly: index, working tree,
submodule checkout. `update()` makes no commit, no push and no network call other than
the tag fetch. With `dry_run=True` it reports the change set and then puts
the consumer back.

CLI (prints one line per staged path):

    python3 tools/bump_consumer.py CONSUMER_DIR --tag vYYYY.MM.DD.N [--dry-run]

Exit status: 0 staged (or dry run done), 1 refused or failed, 2 usage error.
Python 3.9+, standard library only.
"""

import argparse
import json
import os
import re
import subprocess
import sys

PROG = 'bump_consumer'
CATALOG_URL = 'https://github.com/kennylhilljr/skills-catalog.git'
SHARED = '.agents/skills/shared'
LINKS = '.claude/skills'
TARGET_PREFIX = '../../.agents/skills/shared/skills/'
PROTOCOL_FLAGS = ('-c', 'protocol.file.allow=never',
                  '-c', 'protocol.ext.allow=never')
# Every git call: no hooks from the consumer or the submodule, no recursion.
GIT = ('git', '-c', 'core.hooksPath=/dev/null', '-c', 'submodule.recurse=false')
TAG_RE = re.compile(r'^v[0-9]{4}\.[0-9]{2}\.[0-9]{2}\.[0-9]+$')
NAME_RE = re.compile(r'^[a-z0-9]+(-[a-z0-9]+)*$')
CANARY = 'zz-canary'
GITLINK_MODE = '160000'
SYMLINK_MODE = '120000'


ROLLBACK_FAILED = '; rollback failed, check the consumer by hand'


class BumpError(Exception):
    """The bump stopped; the consumer has been put back."""


def git_env():
    """The caller's environment without GIT_* variables, and no prompts."""
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env['GIT_TERMINAL_PROMPT'] = '0'
    return env


def git(cwd, *args, check=True):
    result = subprocess.run(
        list(GIT) + ['-C', cwd] + list(args),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        universal_newlines=True, env=git_env())
    if check and result.returncode != 0:
        raise BumpError('git %s failed' % args[0])
    return result


def fetch_argv(submodule_dir, tag, url, protocol_flags=PROTOCOL_FLAGS):
    """The only network call: one tag, depth 1, no file or ext transport."""
    return (list(GIT) + list(protocol_flags)
            + ['-C', submodule_dir, 'fetch', '--quiet', '--depth', '1',
               '--no-tags', '--no-recurse-submodules', '--no-write-fetch-head',
               url, '+refs/tags/%s:refs/bump-consumer/tag' % tag])


def delivered_names(catalog):
    """Names `link-consumer` links for this catalog.json (same filter)."""
    names = set()
    skills = catalog.get('skills') if isinstance(catalog, dict) else None
    for entry in skills if isinstance(skills, list) else ():
        if not isinstance(entry, dict):
            continue
        name, path = entry.get('name'), entry.get('path')
        if not isinstance(name, str) or not isinstance(path, str):
            continue
        if not path.startswith('skills/') or name == CANARY:
            continue
        if len(name) <= 64 and NAME_RE.fullmatch(name):
            names.add(name)
    return names


def submodule_check(root, catalog_url):
    """DESIGN 4.2 check; returns the pinned (gitlink) commit."""
    entries = git(root, 'config', '-f', '.gitmodules', '-z',
                  '--get-regexp', r'^submodule\..*\.(path|url)$',
                  check=False).stdout
    paths, urls = {}, {}
    for record in entries.split('\0'):
        if not record:
            continue
        key, _, value = record.partition('\n')
        section, _, field = key.rpartition('.')
        (paths if field == 'path' else urls)[section] = value
    sections = [s for s, p in paths.items() if p.strip('/') == SHARED]
    if not sections:
        raise BumpError('shared skills missing')
    for section in sections:
        if urls.get(section) != catalog_url:
            raise BumpError('submodule URL not allowed')
    stage = git(root, 'ls-files', '-s', '--', SHARED).stdout.split()
    if len(stage) < 2 or stage[0] != GITLINK_MODE:
        raise BumpError('shared skills missing')
    status = git(root, 'submodule', 'status', '--', SHARED, check=False)
    line = status.stdout.lstrip('\n')
    if (status.returncode != 0 or not line or line[0] in '-+U'
            or not os.path.isfile(os.path.join(root, SHARED, 'catalog.json'))):
        raise BumpError('shared skills missing')
    return stage[1]


def changed_paths(root):
    """Every path that differs from HEAD (staged, unstaged or untracked)."""
    out = git(root, 'status', '--porcelain=v1', '-z', '--untracked-files=all',
              '--ignore-submodules=none').stdout
    paths, records = [], out.split('\0')
    i = 0
    while i < len(records):
        record = records[i]
        i += 1
        if not record:
            continue
        paths.append(record[3:])
        if record[0] in 'RC':
            i += 1  # the rename source follows
    return sorted(set(paths))


def staged_entries(root):
    """(status, path, old mode, new mode, old sha, new sha) per change."""
    out = git(root, 'diff', '--cached', '--raw', '-z', '--no-renames',
              '--no-abbrev', 'HEAD').stdout
    items = out.split('\0')
    entries = []
    for i in range(0, len(items) - 1, 2):
        meta = items[i].lstrip(':').split()
        if len(meta) < 5:
            continue
        entries.append((meta[4][0], items[i + 1], meta[0], meta[1],
                        meta[2], meta[3]))
    return entries


def head_state(cwd):
    """(commit or '' when unborn, symbolic ref or None) of HEAD."""
    commit = git(cwd, 'rev-parse', '--verify', '-q', 'HEAD',
                 check=False).stdout.strip()
    ref = git(cwd, 'symbolic-ref', '-q', 'HEAD', check=False)
    return commit, (ref.stdout.strip() if ref.returncode == 0 else None)


def verify(root, start, old_commit, new_commit, names, old_names):
    """INV-8 change-set guard; returns the sorted staged paths.

    `start` is the consumer's HEAD state before the run: the tag's tool may
    not commit, switch branches or leave the submodule anywhere but clean
    and detached at the tag's commit.
    """
    if head_state(root) != start:
        raise BumpError('bump change set too wide: consumer HEAD moved')
    sub = os.path.join(root, SHARED)
    if (head_state(sub) != (new_commit, None)
            or git(sub, 'status', '--porcelain', '--untracked-files=all',
                   '--ignore-submodules=none').stdout):
        raise BumpError('bump change set too wide: ' + SHARED)
    for path in changed_paths(root):
        if path != SHARED and not path.startswith(LINKS + '/'):
            raise BumpError('bump change set too wide: ' + path)
    paths = []
    for status, path, old_mode, mode, old_sha, sha in staged_entries(root):
        paths.append(path)
        if path == SHARED:
            if status != 'M' or mode != GITLINK_MODE or sha != new_commit:
                raise BumpError('bump change set too wide: ' + path)
            continue
        name = path[len(LINKS) + 1:] if path.startswith(LINKS + '/') else ''
        if not name or '/' in name:
            raise BumpError('bump change set too wide: ' + path)
        if status == 'D':
            # A removed shared link: the old catalog delivered the name, the
            # tag does not, and the link was exactly the shared one. A
            # project's own link is never removed.
            if (name in names or name not in old_names
                    or old_mode != SYMLINK_MODE
                    or git(root, 'cat-file', 'blob', old_sha).stdout
                    != TARGET_PREFIX + name):
                raise BumpError('bump change set too wide: ' + path)
            continue
        if name not in names or mode != SYMLINK_MODE:
            raise BumpError('bump change set too wide: ' + path)
        target = git(root, 'cat-file', 'blob', sha).stdout
        if target != TARGET_PREFIX + name:
            raise BumpError('bump change set too wide: ' + path)
    for path in changed_paths(root):
        if path not in paths:
            raise BumpError('bump change set too wide: ' + path)
    if new_commit != old_commit and SHARED not in paths:
        raise BumpError('bump change set too wide: ' + SHARED)
    return sorted(paths)


def read_catalog(root):
    try:
        with open(os.path.join(root, SHARED, 'catalog.json'),
                  encoding='utf-8') as handle:
            return json.load(handle)
    except (OSError, ValueError):
        raise BumpError('shared skills missing')


def run_link_consumer(root, *args):
    tool = os.path.join(root, SHARED, 'tools', 'link-consumer')
    if not os.path.isfile(tool) or os.path.islink(tool):
        raise BumpError('link-consumer missing in the tag')
    result = subprocess.run(
        [sys.executable, '-B', '-I', tool, '--root', root] + list(args),
        cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        universal_newlines=True, env=git_env())
    if result.returncode != 0:
        raise BumpError('link-consumer %sfailed'
                        % ('--check ' if args else ''))


class Rollback:
    """Puts the consumer back as the clean HEAD it was before the run.

    `update()` starts only from a tree with no staged, unstaged or untracked
    change, so moving HEAD back to the starting commit and branch, restoring
    the whole tree and removing every untracked file undoes anything the run
    (including the tag's tool) wrote, and touches nothing the consumer had
    before. Ignored files are left alone.
    """

    def __init__(self, root, old_commit):
        self.root = root
        self.sub = os.path.join(root, SHARED)
        self.old_commit = old_commit
        self.start = head_state(root)
        self.sub_start = head_state(self.sub)

    def __call__(self):
        """Restore; True only if the consumer is clean at its starting HEAD,
        the submodule at the old gitlink commit, with no leftover fetch ref.
        Never raises."""
        try:
            return self._restore()
        except Exception:
            return False

    def _restore(self):
        root, sub = self.root, self.sub
        # A HEAD moved to another branch, even an unborn one, comes back;
        # `reset --hard` then repairs a moved starting branch.
        commit, ref = self.start
        if ref and head_state(root)[1] != ref:
            git(root, 'checkout', '-q', '--force', ref[len('refs/heads/'):],
                check=False)
        elif not ref:
            git(root, 'checkout', '-q', '--force', '--detach', commit,
                check=False)
        git(root, 'reset', '-q', '--hard', commit, check=False)
        git(root, 'clean', '-fdq', check=False)
        sub_ref = self.sub_start[1]
        if sub_ref:
            git(sub, 'checkout', '-q', '--force', sub_ref[len('refs/heads/'):],
                check=False)
            git(sub, 'reset', '-q', '--hard', self.old_commit, check=False)
        else:
            git(sub, 'checkout', '-q', '--force', '--detach',
                self.old_commit, check=False)
        git(sub, 'clean', '-fdq', check=False)
        git(sub, 'update-ref', '-d', 'refs/bump-consumer/tag', check=False)
        leftover = git(sub, 'for-each-ref', 'refs/bump-consumer').stdout
        return (head_state(root) == self.start
                and head_state(sub) == self.sub_start
                and self.sub_start[0] == self.old_commit
                and not leftover.strip()
                and not changed_paths(root))


def update(consumer_dir, tag, catalog_url=CATALOG_URL, dry_run=False,
           _protocol_flags=PROTOCOL_FLAGS):
    """Move the consumer to `tag` and stage the bump change set.

    `catalog_url` is the only URL the submodule check allows and the URL the
    tag is fetched from. `_protocol_flags` is a test-only seam so tests can
    fetch from a local bare repository; production never overrides it.
    Returns {"old_commit", "new_commit", "paths"}.
    """
    if not isinstance(tag, str) or not TAG_RE.fullmatch(tag):
        raise BumpError('tag must look like vYYYY.MM.DD.N')
    root = os.path.realpath(consumer_dir)
    top = git(root, 'rev-parse', '--show-toplevel', check=False)
    if top.returncode != 0 or os.path.realpath(top.stdout.strip()) != root:
        raise BumpError('not the root of a git checkout: ' + consumer_dir)
    old_commit = submodule_check(root, catalog_url)
    if not head_state(root)[0]:
        raise BumpError('consumer has no commit')
    dirty = changed_paths(root)
    if dirty:
        raise BumpError('bump change set too wide: ' + dirty[0])
    old_names = delivered_names(read_catalog(root))
    sub = os.path.join(root, SHARED)
    rollback = Rollback(root, old_commit)
    try:
        fetch = subprocess.run(
            fetch_argv(sub, tag, catalog_url, _protocol_flags),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, env=git_env())
        if fetch.returncode != 0:
            raise BumpError('cannot fetch tag ' + tag)
        new_commit = git(sub, 'rev-parse', '--verify', '-q',
                         'refs/bump-consumer/tag^{commit}').stdout.strip()
        git(sub, 'update-ref', '-d', 'refs/bump-consumer/tag')
        git(sub, 'checkout', '-q', '--force', '--detach', new_commit)
        names = delivered_names(read_catalog(root))
        for name in sorted(names):
            path = os.path.join(root, LINKS, name)
            if os.path.lexists(path) and not os.path.islink(path):
                raise BumpError('bump change set too wide: %s/%s'
                                % (LINKS, name))
        run_link_consumer(root)
        run_link_consumer(root, '--check')
        git(root, 'add', '-A', '--', SHARED, LINKS)
        paths = verify(root, rollback.start, old_commit, new_commit, names,
                       old_names)
    except Exception as error:
        restored = rollback()
        if isinstance(error, BumpError):
            if restored:
                raise
            message = str(error)
        else:
            message = 'error: ' + (getattr(error, 'strerror', None)
                                   or type(error).__name__)
        raise BumpError(message + ('' if restored else ROLLBACK_FAILED))
    except BaseException:
        if not rollback():
            print(PROG + ': interrupted' + ROLLBACK_FAILED, file=sys.stderr)
        raise
    if dry_run and not rollback():
        raise BumpError('dry run done' + ROLLBACK_FAILED)
    return {'old_commit': old_commit, 'new_commit': new_commit,
            'paths': paths}


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog=PROG,
        description='Move a consumer checkout to a catalog tag and stage '
                    'the bump change set (no commit, no push).')
    parser.add_argument('consumer_dir', metavar='CONSUMER_DIR')
    parser.add_argument('--tag', required=True, help='vYYYY.MM.DD.N')
    parser.add_argument('--dry-run', action='store_true',
                        help='report the change set, then put the consumer back')
    args = parser.parse_args(argv)
    try:
        result = update(args.consumer_dir, args.tag, dry_run=args.dry_run)
    except BumpError as error:
        print(PROG + ': ' + str(error), file=sys.stderr)
        return 1
    except OSError as error:
        print(PROG + ': error: ' + (error.strerror or 'filesystem error'),
              file=sys.stderr)
        return 1
    for path in result['paths']:
        print(path)
    return 0


if __name__ == '__main__':
    sys.exit(main())
