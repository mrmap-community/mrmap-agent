"""Repair Git's false conflict marker on a new RST section before preflight."""
import re
import subprocess


def repair():
    # Only new, ordinary, staged documentation files. Never edit an existing
    # document, a symlink, an arbitrary path or a real merge conflict.
    added = subprocess.check_output([
        'git', 'diff', '--cached', '--no-renames', '--diff-filter=A',
        '--name-only', '-z', 'HEAD', '--', 'docs/source',
    ])
    for path in added.split(b'\0'):
        if not re.fullmatch(rb'docs/source/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.rst', path):
            continue
        if not subprocess.check_output(['git', 'ls-files', '-s', '--', path]).startswith(b'100644 '):
            continue
        data = subprocess.check_output(['git', 'show', b':' + path])
        if b'\0' in data or re.search(rb'(?m)^(?:<{7}|>{7}|\|{7})', data):
            continue
        # Require a blank-delimited, unindented, seven-letter title. Add one
        # character to its underline. All other diff checks still run normally.
        lines = data.split(b'\n')
        hunks = []
        for i, line in enumerate(lines):
            if (line == b'=======' and i >= 2 and i + 2 < len(lines)
                    and not lines[i - 2] and not lines[i + 1]
                    and re.fullmatch(rb'[A-Za-z]{7}', lines[i - 1])):
                hunks.append(b'@@ -%d,3 +%d,3 @@\n %s\n-=======\n+========\n \n'
                             % (i, i, lines[i - 1]))
        if hunks:
            patch = b'--- a/%s\n+++ b/%s\n' % (path, path) + b''.join(hunks)
            subprocess.run(['git', 'apply', '--index'], input=patch, check=True)


if __name__ == '__main__':
    repair()
