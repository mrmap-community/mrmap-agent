"""Native Git merge baseline shared by the unprivileged and trusted jobs."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path


MARKERS = re.compile(rb'^(?:<{7,}|>{7,}|\|{7,})(?:[ \t]|$)', re.M)


SEPARATORS = re.compile(rb'^={7,}\r?$', re.M)


def git(repo, *args, check=True):
    return subprocess.run(['git', '-c', 'core.hooksPath=/dev/null',
                           '-c', 'merge.conflictStyle=merge', *args],
                          cwd=repo, check=check, stdout=subprocess.PIPE,
                          env={**os.environ, 'GIT_CONFIG_NOSYSTEM': '1',
                               'GIT_CONFIG_GLOBAL': '/dev/null',
                               'GIT_LFS_SKIP_SMUDGE': '1'})


def protected(path):
    return bool(set(path.split('/')) & {'.github', '.gitmodules', '.opencode',
                                       'opencode.json', 'opencode.jsonc', '.serena'})


def merge_tree(repo, task):
    head, base = task['sha'], task['base_sha']
    if not all(re.fullmatch(r'[0-9a-f]{40}', sha) for sha in (head, base)):
        raise ValueError('Invalid pinned merge commits')
    result = git(repo, 'merge-tree', '--write-tree', '-z', head, base, check=False)
    if result.returncode != 1:
        raise ValueError('Expected native Git merge conflicts; refresh the candidate')
    parts = result.stdout.split(b'\0')
    tree = parts[0].decode()
    stages = {}
    for entry in parts[1:]:
        if not entry:
            break
        info, raw_path = entry.split(b'\t', 1)
        mode, blob, stage = info.decode().split()
        path = raw_path.decode()
        stages.setdefault(path, {})[stage] = (mode, blob)
    if not stages:
        raise ValueError('No supported conflicting paths')
    for path, entries in stages.items():
        if protected(path) or set(entries) != {'1', '2', '3'}:
            raise ValueError(f'Protected or non-text-edit conflict: {path!r}')
        modes = {mode for mode, _ in entries.values()}
        if len(modes) != 1 or not modes <= {'100644', '100755'}:
            raise ValueError(f'Unsupported file-type/mode conflict: {path!r}')
        for _, blob in entries.values():
            if b'\0' in git(repo, 'cat-file', 'blob', blob).stdout:
                raise ValueError(f'Binary conflict: {path!r}')
        merged = git(repo, 'show', f'{tree}:{path}').stdout
        if not MARKERS.search(merged):
            raise ValueError(f'Conflict has no text markers: {path!r}')
    return tree, {path: entries['2'][0] for path, entries in stages.items()}


def checkout(repo, task):
    if not all(re.fullmatch(r'[0-9a-f]{40}', task[key]) for key in ('sha', 'base_sha')):
        raise ValueError('Invalid pinned merge commits')
    repo = Path(repo)
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, 'init', '-q')
    git(repo, 'config', 'core.hooksPath', '/dev/null')
    git(repo, 'remote', 'add', 'origin', 'https://github.com/mrmap-community/mrmap.git')
    # Shallow fetches cannot reliably find the real common ancestor.
    git(repo, 'fetch', '--no-tags', 'origin', task['sha'], task['base_sha'])
    tree, paths = merge_tree(repo, task)
    baseline = git(repo, '-c', 'user.name=MrMap merge baseline', '-c',
                   'user.email=mrmap-opencode@users.noreply.github.com',
                   'commit-tree', tree, '-p', task['sha'], '-p', task['base_sha'],
                   '-m', 'Temporary native merge baseline').stdout.decode().strip()
    git(repo, 'checkout', '--quiet', '--detach', baseline)
    return sorted(paths)


def validate(repo, task):
    tree, paths = merge_tree(repo, task)
    if git(repo, 'rev-parse', 'HEAD^{tree}').stdout.decode().strip() != tree:
        raise ValueError('Native merge baseline changed')
    changed = set(git(repo, 'diff', '--cached', '--name-only', '--no-renames', '-z',
                      'HEAD').stdout.decode().rstrip('\0').split('\0'))
    if changed != set(paths):
        raise ValueError('Resolution must modify all and only the conflicting files')
    for path, mode in paths.items():
        entry = git(repo, 'ls-files', '--stage', '-z', '--', path).stdout
        if not entry.startswith(mode.encode() + b' ') or not entry.endswith(b'\t' + path.encode() + b'\0'):
            raise ValueError(f'Conflict resolution changed file type or removed {path!r}')
        blob = git(repo, 'show', ':' + path).stdout
        if b'\0' in blob or MARKERS.search(blob):
            raise ValueError(f'Unresolved or binary conflict in {path!r}')
        # A lone leftover separator is also a conflict marker unless it was
        # already present as ordinary text (for example an RST heading).
        if len(SEPARATORS.findall(blob)) > max(
                len(SEPARATORS.findall(git(repo, 'show', f'{side}:{path}').stdout))
                for side in (task['sha'], task['base_sha'])):
            raise ValueError(f'Unresolved merge separator in {path!r}')
    return git(repo, 'write-tree').stdout.decode().strip()


DETERMINISTIC_CONFLICT = 42


def _main():
    operation = sys.argv[1]
    if operation not in {'checkout', 'validate'}:
        raise ValueError('Unknown conflict operation')
    task = json.loads(os.environ['TASK'])
    try:
        if operation == 'checkout':
            print(json.dumps(checkout(sys.argv[2], task)))
        else:
            print(validate(sys.argv[2], task))
    except ValueError as exc:
        # A conflict the resolver cannot express (binary, protected, marker-less)
        # is a property of the candidate, not of the platform: retrying it burns
        # model capacity forever (#743/#1694 died ~40 nights on exactly this).
        # Exit 42 lets the workflow route it to a one-shot human escalation
        # instead of the transient retry budget. Malformed input or an unknown
        # operation stays exit 1: those are platform errors, not the candidate.
        print(f'error: deterministic merge conflict: {exc}', file=sys.stderr)
        raise SystemExit(DETERMINISTIC_CONFLICT)


if __name__ == '__main__':
    _main()
