"""Native Git merge baseline shared by the unprivileged and trusted jobs."""
import gettext
import io
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
from pathlib import Path


MARKERS = re.compile(rb'^(?:<{7,}|>{7,}|\|{7,})(?:[ \t]|$)', re.M)


SEPARATORS = re.compile(rb'^={7,}\r?$', re.M)

# Exact maintained Django catalogue, not a suffix/path-wide binary exception.
GETTEXT_PO = 'backend/locale/de/LC_MESSAGES/django.po'
GETTEXT_MO = 'backend/locale/de/LC_MESSAGES/django.mo'
GETTEXT_MAX = 2_000_000
MO_MAGIC = {b'\xde\x12\x04\x95', b'\x95\x04\x12\xde'}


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
    generated = task.get('gettext_merge') is True and GETTEXT_MO in stages
    if generated and GETTEXT_PO not in stages:
        # The canonical source may already have merged cleanly (MrMap #2342).
        # Admit only the exact regular source in the immutable native tree.
        # It is not a model-editable path and must compile before admission.
        entry = git(repo, 'ls-tree', '-z', tree, '--', GETTEXT_PO).stdout
        if not re.fullmatch(rb'100644 blob [0-9a-f]{40}\t' +
                            re.escape(GETTEXT_PO.encode()) + rb'\0', entry):
            raise ValueError('Missing or non-regular native gettext source')
        compiled_gettext(git(repo, 'show', f'{tree}:{GETTEXT_PO}').stdout)
        if set(stages) == {GETTEXT_MO}:
            raise ValueError('Generated-only conflict requires a deterministic-only task')
    for path, entries in stages.items():
        if protected(path) or set(entries) != {'1', '2', '3'}:
            raise ValueError(f'Protected or non-text-edit conflict: {path!r}')
        modes = {mode for mode, _ in entries.values()}
        if len(modes) != 1 or not modes <= {'100644', '100755'}:
            raise ValueError(f'Unsupported file-type/mode conflict: {path!r}')
        if generated and path == GETTEXT_MO:
            if modes != {'100644'}:
                raise ValueError('Unsupported gettext artifact mode')
            for _, blob in entries.values():
                content = git(repo, 'cat-file', 'blob', blob).stdout
                if not valid_catalogue(content):
                    raise ValueError('Invalid native gettext binary stage')
            continue
        if generated and path == GETTEXT_PO and modes != {'100644'}:
            raise ValueError('Unsupported gettext source mode')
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
    # Generated artifacts are never sent to the model as editable conflicts.
    return sorted(path for path in paths if not generated_path(task, paths, path))


def generated_path(task, paths, path):
    return (task.get('gettext_merge') is True and path == GETTEXT_MO
            and GETTEXT_MO in paths)


def valid_catalogue(content):
    if not 28 <= len(content) <= GETTEXT_MAX or content[:4] not in MO_MAGIC:
        return False
    try:
        gettext.GNUTranslations(io.BytesIO(content))
    except (OSError, ValueError, UnicodeError, LookupError, OverflowError, struct.error):
        return False
    return True


def compiled_gettext(source):
    """Compile staged canonical source using only the installed trusted tool.

    No repository code, locale configuration, environment or generated binary
    is used as input. Diagnostics never relay catalogue contents.
    """
    if not 0 < len(source) <= GETTEXT_MAX or b'\0' in source or MARKERS.search(source):
        raise ValueError('Invalid gettext source')
    env = {'PATH': '/usr/bin:/bin', 'HOME': '/nonexistent', 'LC_ALL': 'C', 'TZ': 'UTC'}
    with tempfile.TemporaryDirectory(prefix='mrmap-gettext-') as name:
        folder = Path(name)
        po, mo = folder / 'django.po', folder / 'django.mo'
        po.write_bytes(source)
        try:
            subprocess.run(['/usr/bin/msgfmt', '--check-format', '-o', str(mo), str(po)],
                           cwd=folder, env=env, check=True, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError('Trusted gettext compilation failed') from exc
        result = mo.read_bytes()
    if not valid_catalogue(result):
        raise ValueError('Invalid compiled gettext artifact')
    return result


def validate_text_resolution(repo, task, *, check_generated=True):
    tree, paths = merge_tree(repo, task)
    if git(repo, 'rev-parse', 'HEAD^{tree}').stdout.decode().strip() != tree:
        raise ValueError('Native merge baseline changed')
    changed = set(git(repo, 'diff', '--cached', '--name-only', '--no-renames', '-z',
                      'HEAD').stdout.decode().rstrip('\0').split('\0'))
    generated = generated_path(task, paths, GETTEXT_MO)
    required = set(paths) - ({GETTEXT_MO} if generated else set())
    if not required <= changed <= set(paths):
        raise ValueError('Resolution must modify all and only the conflicting files')
    for path, mode in paths.items():
        entry = git(repo, 'ls-files', '--stage', '-z', '--', path).stdout
        if not entry.startswith(mode.encode() + b' ') or not entry.endswith(b'\t' + path.encode() + b'\0'):
            raise ValueError(f'Conflict resolution changed file type or removed {path!r}')
        if generated and path == GETTEXT_MO and not check_generated:
            continue
        blob = git(repo, 'show', ':' + path).stdout
        if generated and path == GETTEXT_MO:
            if blob != compiled_gettext(git(repo, 'show', ':' + GETTEXT_PO).stdout):
                raise ValueError('Gettext artifact differs from deterministic compilation')
            continue
        if b'\0' in blob or MARKERS.search(blob):
            raise ValueError(f'Unresolved or binary conflict in {path!r}')
        # A lone leftover separator is also a conflict marker unless it was
        # already present as ordinary text (for example an RST heading).
        if len(SEPARATORS.findall(blob)) > max(
                len(SEPARATORS.findall(git(repo, 'show', f'{side}:{path}').stdout))
                for side in (task['sha'], task['base_sha'])):
            raise ValueError(f'Unresolved merge separator in {path!r}')
    return generated


def regenerate(repo, task):
    """Regenerate the one admitted artifact after staging model text edits."""
    if not validate_text_resolution(repo, task, check_generated=False):
        raise ValueError('No admitted gettext conflict to regenerate')
    content = compiled_gettext(git(repo, 'show', ':' + GETTEXT_PO).stdout)
    with tempfile.TemporaryDirectory(prefix='mrmap-gettext-blob-') as name:
        blob = Path(name) / 'candidate.mo'
        blob.write_bytes(content)
        oid = git(repo, 'hash-object', '-w', '--no-filters', str(blob)).stdout.decode().strip()
    if not re.fullmatch(r'[0-9a-f]{40}', oid):
        raise ValueError('Invalid compiled gettext object')
    git(repo, 'update-index', '--cacheinfo', '100644', oid, GETTEXT_MO)
    git(repo, 'checkout-index', '--force', '--', GETTEXT_MO)
    return validate(repo, task)


def validate(repo, task):
    validate_text_resolution(repo, task)
    return git(repo, 'write-tree').stdout.decode().strip()


DETERMINISTIC_CONFLICT = 42


def _main():
    operation = sys.argv[1]
    if operation not in {'checkout', 'validate', 'regenerate'}:
        raise ValueError('Unknown conflict operation')
    task = json.loads(os.environ['TASK'])
    try:
        if operation == 'checkout':
            print(json.dumps(checkout(sys.argv[2], task)))
        elif operation == 'regenerate':
            print(regenerate(sys.argv[2], task))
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
