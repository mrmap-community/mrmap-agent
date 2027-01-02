"""Read-only, bounded Cobertura hints from the native QA artifact.

This is not a SonarQube new-code calculation, an approval, or a quality gate.
Only the context-preparation path uses it; dispatcher identities are unchanged.
"""
import hashlib
import io
import json
import re
import subprocess
import xml.etree.ElementTree as ET
import zipfile
from urllib.parse import quote

REPO = 'mrmap-community/mrmap'
MAX_ZIP = 12 * 1024 * 1024
MAX_XML = 8 * 1024 * 1024
MAX_FILES = 30
MAX_HINT = 12000
SHA = re.compile(r'[0-9a-f]{40}')
DIGEST = re.compile(r'sha256:[0-9a-f]{64}')
PY_PATH = re.compile(r'backend/(?:[A-Za-z0-9_]+/)*[A-Za-z0-9_]+\.py')


def fetch_bytes(path, limit):
    """Fixed repository API endpoint; never follow an artifact-supplied URL."""
    result = subprocess.run(['gh', 'api', f'repos/{REPO}/{path}'],
                            capture_output=True, timeout=60)
    if result.returncode or len(result.stdout) > limit:
        raise ValueError('artifact/log unavailable or too large')
    return result.stdout


def checkout_pair(log, head):
    """Obtain the exact Git checkout from native actions/checkout log lines."""
    text = log.decode('utf-8-sig')
    matches = re.findall(
        r'^\S+ HEAD is now at ([0-9a-f]{7,40}) Merge ([0-9a-f]{40}) into ([0-9a-f]{40})\s*$',
        text, re.M)
    if len(matches) != 1 or matches[0][1] != head:
        raise ValueError('no unique native PR merge checkout')
    short, _, base = matches[0]
    full = [line for line in re.findall(r'^\S+ ([0-9a-f]{40})\s*$', text, re.M)
            if line.startswith(short)]
    if len(full) != 1:
        raise ValueError('no unique full merge revision')
    return base, full[0]


def added_lines(file):
    """Reject missing/truncated patches; only count actual added lines."""
    patch = file.get('patch')
    if not isinstance(patch, str):
        raise ValueError('unavailable patch')
    added = set()
    deleted = 0
    line = None
    for row in patch.splitlines():
        if row.startswith('@@'):
            match = re.match(r'^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@', row)
            if not match:
                raise ValueError('malformed hunk')
            line = int(match[1])
        elif line is None:
            raise ValueError('missing hunk')
        elif row.startswith('+'):
            if line <= 0 or line in added:
                raise ValueError('invalid added line')
            added.add(line)
            line += 1
        elif row.startswith(' '):
            line += 1
        elif row.startswith('-'):
            deleted += 1
        elif row != r'\ No newline at end of file':
            raise ValueError('unrecognized diff row')
    if len(added) != file.get('additions') or deleted != file.get('deletions'):
        raise ValueError('incomplete patch')
    return added


def extract_xml(blob, digest, size):
    if (not DIGEST.fullmatch(digest) or len(blob) != size or len(blob) > MAX_ZIP
            or 'sha256:' + hashlib.sha256(blob).hexdigest() != digest):
        raise ValueError('artifact integrity mismatch')
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        entries = [item for item in archive.infolist() if item.filename == 'coverage.xml']
        if len(entries) != 1 or not 0 < entries[0].file_size <= MAX_XML:
            raise ValueError('missing, ambiguous or oversized coverage XML')
        with archive.open(entries[0]) as stream:
            xml = stream.read(MAX_XML + 1)
    if len(xml) > MAX_XML or b'<!DOCTYPE' in xml or b'<!ENTITY' in xml or b'\x00' in xml:
        raise ValueError('unsafe XML')
    root = ET.fromstring(xml)
    if root.tag != 'coverage':
        raise ValueError('not Cobertura XML')
    return root


def line_report(root, changed):
    """Numeric data only; no artifact text, source, paths or instructions echoed."""
    reports = []
    seen = set()
    for cls in root.findall('./packages/package/classes/class'):
        name = 'backend/' + cls.get('filename', '')
        if name not in changed:
            continue
        if name in seen:
            raise ValueError('ambiguous XML class')
        seen.add(name)
        zero, branches, executable = [], [], set()
        for row in cls.findall('./lines/line'):
            number = row.get('number', '')
            if not re.fullmatch(r'[1-9][0-9]{0,6}', number):
                raise ValueError('invalid line number')
            n = int(number)
            if n not in changed[name]:
                continue
            hits = row.get('hits', '')
            if n in executable or not re.fullmatch(r'[0-9]{1,12}', hits):
                raise ValueError('duplicate or invalid coverage line')
            executable.add(n)
            if int(hits) == 0:
                zero.append(n)
            if row.get('branch') == 'true':
                condition = re.fullmatch(r'\d{1,3}% \((\d{1,6})/(\d{1,6})\)',
                                         row.get('condition-coverage', ''))
                if not condition:
                    raise ValueError('invalid branch counts')
                hit, total = map(int, condition.groups())
                if not 0 <= hit <= total or total == 0:
                    raise ValueError('invalid branch counts')
                if hit < total:
                    missing = row.get('missing-branches', '')
                    if not re.fullmatch(r'(?:exit|[1-9][0-9]{0,6})(?:,(?:exit|[1-9][0-9]{0,6}))*', missing):
                        raise ValueError('invalid branch destinations')
                    branches.append([n, hit, total, missing])
        reports.append({'path': name, 'executable_added_lines': len(executable),
                        'zero_hits': sorted(zero), 'incomplete_branches': sorted(branches)})
    # Files absent from the coverage report are explicitly unknown, not covered.
    return sorted(reports, key=lambda x: x['path']), sorted(set(changed) - seen)


def collect(api, run, pn, head, *, download=fetch_bytes):
    """Best-effort evidence for an exact, first-attempt, native QA failure."""
    try:
        if not SHA.fullmatch(head) or not isinstance(run, int) or run <= 0:
            return ''
        meta = api(f'actions/runs/{run}')
        if (meta.get('id') != run or meta.get('head_sha') != head
                or meta.get('event') != 'pull_request' or meta.get('run_attempt') != 1
                or meta.get('path') != '.github/workflows/quality-assurance.yml'
                or meta.get('name') != 'Quality Assurance'
                or meta.get('status') != 'completed' or meta.get('conclusion') != 'failure'
                or meta.get('repository', {}).get('full_name') != REPO
                or meta.get('head_repository', {}).get('full_name') != REPO
                or not any(p.get('number') == pn and p.get('head', {}).get('sha') == head
                           for p in meta.get('pull_requests', []))):
            return ''
        jobs = api(f'actions/runs/{run}/jobs?per_page=100&filter=latest')
        if jobs.get('total_count') != len(jobs['jobs']):
            return ''
        if [j.get('name') for j in jobs['jobs']
                if j.get('conclusion') not in {'success', 'skipped', 'neutral'}] != ['sonarcloud']:
            return ''
        coverage = [j for j in jobs['jobs'] if j.get('name') == 'backend-coverage']
        if len(coverage) != 1:
            return ''
        job = coverage[0]
        if (job.get('run_id') != run or job.get('run_attempt') != 1
                or job.get('head_sha') != head or job.get('conclusion') != 'success'
                or job.get('status') != 'completed' or not isinstance(job.get('id'), int)):
            return ''
        base, merge = checkout_pair(download(f'actions/jobs/{job["id"]}/logs', MAX_ZIP), head)
        commit = api(f'git/commits/{merge}')
        if commit.get('sha') != merge or [p.get('sha') for p in commit['parents']] != [base, head]:
            return ''
        comparison = api(f'compare/{base}...{merge}')
        if (comparison.get('status') != 'ahead'
                or comparison.get('base_commit', {}).get('sha') != base
                or comparison.get('merge_base_commit', {}).get('sha') != base
                or not isinstance(comparison.get('files'), list) or len(comparison['files']) >= 300):
            return ''
        files = [f for f in comparison['files']
                 if PY_PATH.fullmatch(f.get('filename', ''))
                 and not f['filename'].startswith('backend/tests/')
                 and f.get('status') in {'added', 'modified'} and f.get('additions', 0) > 0]
        if not 0 < len(files) <= MAX_FILES:
            return ''
        changed = {}
        unverified = []
        for file in files:
            path = file['filename']
            if path in changed:
                return ''
            # Compare's file blob belongs to the actual merge tree; verify that
            # the same line numbers apply to the PR head, not a base-only edit.
            blob = api(f'contents/{quote(path, safe="/")}?ref={head}', missing=True)
            if not blob or blob.get('type') != 'file' or blob.get('sha') != file.get('sha'):
                unverified.append(path)
                continue
            if not SHA.fullmatch(blob['sha']):
                return ''
            changed[path] = added_lines(file)
        if not changed:
            return ''
        listing = api(f'actions/runs/{run}/artifacts?per_page=100')
        if listing.get('total_count') != len(listing['artifacts']):
            return ''
        artifacts = [a for a in listing['artifacts'] if a.get('name') == 'backend-coverage']
        if len(artifacts) != 1:
            return ''
        artifact = artifacts[0]
        arun = artifact.get('workflow_run', {})
        size, digest, aid = artifact.get('size_in_bytes'), artifact.get('digest'), artifact.get('id')
        if (artifact.get('expired') is not False or arun.get('id') != run or arun.get('head_sha') != head
                or not isinstance(size, int) or not 0 < size <= MAX_ZIP
                or not isinstance(digest, str) or not DIGEST.fullmatch(digest)
                or not isinstance(aid, int) or aid <= 0):
            return ''
        root = extract_xml(download(f'actions/artifacts/{aid}/zip', MAX_ZIP), digest, size)
        reports, absent = line_report(root, changed)
        if not any(r['zero_hits'] or r['incomplete_branches'] for r in reports):
            return ''
        report = json.dumps({'head': head, 'base': base, 'merge': merge, 'run': run,
                             'artifact': aid, 'digest': digest, 'files': reports,
                             'not_in_xml': absent, 'unverified_paths': sorted(unverified)},
                            separators=(',', ':'), sort_keys=True)
        return report if len(report) <= MAX_HINT else ''
    except (ValueError, KeyError, TypeError, AttributeError, OSError, RuntimeError,
            subprocess.TimeoutExpired, zipfile.BadZipFile, ET.ParseError):
        return ''
