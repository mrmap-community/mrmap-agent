"""Emit a bounded, credential-masked tail of a private phase log on failure.

Private phase logs keep model output out of the Actions log. When a phase dies
after seconds the operator still needs its cause (preflight-2 and work-1 burned
hundreds of retries before their reasons were reproduced by hand), so failures
print only lines that look like diagnostics, masked and truncated, and never
let the report itself fail the phase.
"""
import re
import sys

LIMIT = 20
WIDTH = 200
KEEP = re.compile(
    r'error|fail|exception|traceback|refus|denied|fatal|invalid|assert|'
    r'not found|policy|exit code|jq:|unauthori[sz]ed|forbidden|exceed|'
    r'conflict|protected', re.I)
SECRET = re.compile(
    r'gh[sup]_[A-Za-z0-9]{4,}|github_pat_[A-Za-z0-9_]{6,}|gho_[A-Za-z0-9]{4,}|'
    r'xapp-[A-Za-z0-9]{6,}|Bearer\s+[A-Za-z0-9._\-]+|'
    r'(password|passwd|token|secret|authorization|api[-_]?key)'
    r'\s*[=:]\s*\S+(?:\s+[A-Za-z0-9._\-]+)?', re.I)


def report(path, phase):
    try:
        with open(path, errors='ignore') as handle:
            lines = handle.read().splitlines()
    except OSError:
        return
    shown = 0
    for line in lines:
        if shown >= LIMIT:
            return
        if KEEP.search(line):
            safe = SECRET.sub('***', ' '.join(line.split()))[:WIDTH]
            print(f'phase-report[{phase}]: {safe}', flush=True)
            shown += 1


if __name__ == '__main__':
    try:
        report(sys.argv[1], sys.argv[2])
    except Exception:
        pass
    raise SystemExit(0)
