#!/usr/bin/env python3
"""Independent technical reviewer role: discovery, prompt preparation and publication.

The reviewer is a separate agent identity and OpenCode session; it never trusts
the build agent's summary. No GitHub credential ever reaches the model. Only
the hosted publish job holds the separate reviewer App token, and it publishes
native pull request reviews for the exact head commit that was analyzed.
"""
import hashlib
import json
import os
import re
import sys
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import agent
from agent import (OWNER, REPO, APPROVED, PAUSED, ADOPTED_PRS, api, query, output,
                   labels, permitted_pr, task_branch, target, candidate_key)

REVIEW_WORKER = 'review-work.yml'
REVIEW_NAME = 'MrMap Review task'
STATUS_CONTEXT = 'MrMap Technical Review'
PROMPT_FILE = Path(__file__).resolve().parents[1] / 'prompts/review-v1.md'
DIAGNOSIS_PROMPT_FILE = Path(__file__).resolve().parents[1] / 'prompts/diagnosis-v1.md'
PRIORITIES = ('P0', 'P1', 'P2', 'P3')
BLOCKERS = {'P0', 'P1'}
MAX_FINDINGS = 50
# Synonym field names seen in live model output, mapped onto the canonical finding
# schema. They are promoted only when the canonical field is absent and the synonym
# carries real text, so a finding that simply omits a required field still fails
# closed (see validate_review): nothing is invented, only substance is rescued.
FINDING_SYNONYMS = {'path': 'file', 'scenario': 'reproduction', 'test': 'regression_test'}
MARKER = re.compile(r'^MrMap-Review-Commit: ([0-9a-f]{40})$', re.M)
META = re.compile(r'<!-- MrMap-Review-Meta: (\{.*?\}) -->')
FINDING = re.compile(r'<!-- MrMap-Finding: ([0-9a-f]{16}) -->')
REVIEW_LABELS = {'agent: changes requested', 'agent: technical review passed',
                 'agent: ready for human review', 'agent: review failed'}
# Independent diagnosis (#71): when automated repair or review cycles stall, a
# bounded diagnosis role writes a plan instead of the pipeline pausing silently.
# Requests are GitHub-native issue comments, so a paused queue keeps the audit trail.
DIAGNOSIS_REQUEST = re.compile(r'^<!-- mrmap-diagnosis-request (\d+) ([0-9a-f]{40}) -->$', re.M)
DIAGNOSIS_PLAN = re.compile(r'^<!-- mrmap-diagnosis (\d+) ([0-9a-f]{40}) ([0-9a-f]{64}) -->$', re.M)
# Written only by this reviewer's own pause(); a human `agent: paused` never
# carries it, so an automated pause stays distinguishable from a human decision.
AUTOMATED_PAUSE = re.compile(r'^<!-- mrmap-review-automated-pause (\d+) ([0-9a-f]{40}) -->$', re.M)


def diagnosis_max():
    return min(4, max(1, int(os.getenv('AGENT_DIAGNOSIS_MAX_PER_PR') or '2')))


def review_bot():
    return (os.getenv('AGENT_REVIEW_BOT_LOGIN') or 'mrmap-review-bot[bot]').lower()


def enabled():
    return os.getenv('AGENT_REVIEW_ENABLED') == 'true'


def max_cycles():
    return min(10, max(1, int(os.getenv('AGENT_REVIEW_MAX_CYCLES') or '3')))


def parallel():
    return min(4, max(0, int(os.getenv('AGENT_REVIEW_PARALLEL') or '1')))


def approve_enabled():
    return os.getenv('AGENT_REVIEW_APPROVE') == 'true'


def ci_ready(sha, branch):
    """All current push/pull_request workflow runs completed without failure."""
    runs = [r for r in api(query('actions/runs', head_sha=sha), pages=True)
            if r.get('head_branch') == branch and r.get('event') in {'push', 'pull_request'}]
    latest = {}
    for run in sorted(runs, key=lambda x: x['id'], reverse=True):
        latest.setdefault((run['workflow_id'], run['event']), run)
    runs = list(latest.values())
    if not runs or any(r['status'] != 'completed' for r in runs):
        return False, runs
    return all(r['conclusion'] in {'success', 'neutral', 'skipped'} for r in runs), runs


def issue_number(pr):
    for n, (pn, _, _) in ADOPTED_PRS.items():
        if pr['number'] == pn:
            return n
    match = re.fullmatch(r'agent/issue-([1-9]\d*)(?:-v\d+)?', pr['head']['ref'])
    if match:
        return int(match.group(1))
    match = re.search(r'^MrMap-Issue: ([1-9]\d*)$', pr.get('body') or '', re.M)
    if not match:
        match = re.search(r'Closes #([1-9]\d*)', pr.get('body') or '')
    return int(match.group(1)) if match else None


def bot_reviews(pn):
    """Prior formal reviews published by this reviewer identity, oldest first."""
    return marked_reviews(api(query(f'pulls/{pn}/reviews'), pages=True))


def marked_reviews(reviews):
    marked = []
    for r in reviews:
        if (r.get('user') or {}).get('login', '').lower() != review_bot():
            continue
        match = MARKER.search(r.get('body') or '')
        # A marker is not evidence that GitHub attached the review to that
        # commit. Never let a mismatched review consume a head's review cycle.
        if match and r.get('commit_id') == match.group(1):
            marked.append({'id': r['id'], 'sha': match.group(1), 'state': r['state'],
                           'body': r.get('body') or '', 'submitted': r.get('submitted_at') or ''})
    return sorted(marked, key=lambda r: (r['submitted'], r['id']))


def stalled_on_head(marked, sha):
    """Native review history itself establishes a machine hold, even when
    publication of the separate request comment was interrupted."""
    if not marked or marked[-1]['sha'] != sha or marked[-1]['state'] != 'CHANGES_REQUESTED':
        return False
    if len(marked) >= max_cycles():
        return True
    if len(marked) < 2:
        return False
    try:
        fingerprints = [set(json.loads(META.search(r['body']).group(1)).get('fingerprints') or [])
                        for r in marked[-2:]]
    except (AttributeError, ValueError, TypeError):
        return False
    return bool(fingerprints[0] and fingerprints[0] == fingerprints[1])


def fingerprint(finding):
    seed = f"{finding['path']}:{finding['category']}:{(finding['line'] or 1) // 10}"
    return hashlib.sha1(seed.encode()).hexdigest()[:16]


def issue_comments(n, api_fn=None):
    return (api_fn or api)(query(f'issues/{n}/comments'), pages=True)


def issue_comment_bodies(n, api_fn=None):
    return [c.get('body') or '' for c in issue_comments(n, api_fn)]


def comment_author(comment):
    return (comment.get('user') or {}).get('login', '').lower()


def trusted_request(comment):
    return comment_author(comment) in {agent.BOT.lower(), review_bot()}


def diagnosis_state(n, pn, sha, api_fn=None):
    """Pending trusted request, exact-head plans and all plans for this PR."""
    pending = False
    plans_here, plans_total = set(), set()
    for comment in issue_comments(n, api_fn):
        body = comment.get('body') or ''
        # Only the independent reviewer can grant another bounded attempt.
        match = DIAGNOSIS_PLAN.search(body)
        if match and comment_author(comment) == review_bot() and int(match[1]) == pn:
            plans_total.add((match[2], match[3]))
            if match[2] == sha:
                plans_here.add(match[3])
        match = DIAGNOSIS_REQUEST.search(body)
        if trusted_request(comment) and match and int(match[1]) == pn and match[2] == sha:
            pending = True
    return pending, len(plans_here), len(plans_total)


def diagnosis_plan(n, pn, sha, api_fn=None):
    """Published diagnosis plan by the independent reviewer, for this head."""
    for comment in issue_comments(n, api_fn):
        body = comment.get('body') or ''
        match = DIAGNOSIS_PLAN.search(body)
        if comment_author(comment) == review_bot() and match and int(match[1]) == pn and match[2] == sha:
            return body
    return None


def automated_pause(n, pn, sha, api_fn=None):
    """The latest native pause event must be the reviewer's own label action.

    A stale or forged comment must never override a subsequent human pause.
    Missing timeline or provenance fails closed.
    """
    fetch = api_fn or api
    events = fetch(query(f'issues/{n}/events'), pages=True)
    pauses = [event for event in events if event.get('event') in {'labeled', 'unlabeled'}
              and (event.get('label') or {}).get('name') == PAUSED]
    if not pauses:
        return False
    last = pauses[-1]
    if (last.get('event') != 'labeled' or
            (last.get('actor') or {}).get('login', '').lower() != review_bot()
            or not last.get('created_at')):
        return False
    for comment in issue_comments(n, api_fn):
        match = AUTOMATED_PAUSE.search(comment.get('body') or '')
        if (comment_author(comment) == review_bot() and match and int(match[1]) == pn
                and match[2] == sha and (comment.get('created_at') or '') >= last['created_at']):
            return True
    return False


def candidate(pn):
    def skip(reason):
        print(f'Skipping review of PR #{pn}: {reason}', flush=True)
        return None

    pr = api(f'pulls/{pn}')
    if pr['state'] != 'open' or pr.get('draft'):
        return skip('not open or still a draft')
    if (pr['head'].get('repo') or {}).get('full_name') != REPO:
        return skip('head is not in the repository')
    n = issue_number(pr)
    if not n:
        return skip('no linked issue')
    issue = api(f'issues/{n}')
    if issue['state'] != 'open' or 'pull_request' in issue:
        return skip('issue is not approved/open')
    labels_here = labels(issue)
    paused = PAUSED in labels_here
    base = target(issue)
    if not permitted_pr(n, pr, base):
        return skip('PR identity or target not permitted')
    sha = pr['head']['sha']
    pending, plans_here, plans_total = diagnosis_state(n, pn, sha)
    # A published plan for this exact head answers its request.
    pending = pending and not plans_here
    if paused:
        # A human pause stays absolute. This reviewer's own pause leaves exactly
        # one bounded door open (#71): the independent diagnosis of the very head
        # the reviewer gave up on. Nothing else resumes work while paused — and
        # only the reviewer itself can ever write that marker, so the door can
        # never be forged by an unrelated comment.
        if not (APPROVED in labels_here and pending and automated_pause(n, pn, sha)):
            return skip('issue paused')
    elif APPROVED not in labels_here:
        return skip('issue is not approved/open')
    if pending:
        # The build agent (escalate_ci) or this reviewer requested a diagnosis of
        # this exact head. Red CI does not block it: failing checks are frequently
        # the diagnosis subject; every other gate above still applies.
        if plans_total >= diagnosis_max():
            return skip(f'independent diagnosis budget of {diagnosis_max()} plans exhausted')
        return {'pr': pn, 'issue': n, 'kind': 'diagnosis', 'branch': pr['head']['ref'],
                'base': base, 'sha': sha, 'cycles': len(bot_reviews(pn)),
                'issue_updated': agent.issue_revision(issue)}
    ready, _ = ci_ready(sha, pr['head']['ref'])
    if not ready:
        return skip('required CI has not completed successfully')
    marked = bot_reviews(pn)
    if any(r['sha'] == sha for r in marked):
        if stalled_on_head(marked, sha) and not plans_here and plans_total < diagnosis_max():
            request_diagnosis({'issue': n, 'pr': pn, 'sha': sha},
                              'native review history confirms a stalled correction')
        return skip('head commit already reviewed')
    if len(marked) >= max_cycles() and not (plans_here and plans_total <= diagnosis_max()):
        # A new head after budget exhaustion must not stall invisibly (#1537):
        # ask the independent diagnosis, bounded per PR; beyond the cap only
        # a human reapproval reopens the review flow.
        if plans_total < diagnosis_max():
            request_diagnosis({'issue': n, 'pr': pn, 'sha': sha},
                              f'the automated review budget of {max_cycles()} cycles is exhausted '
                              f'while PR #{pn} moved on to a new head')
        return skip('automated review cycle budget exhausted')
    return {'pr': pn, 'issue': n, 'kind': 'review', 'branch': pr['head']['ref'],
            'base': base, 'sha': sha, 'cycles': len(marked),
            'issue_updated': agent.issue_revision(issue)}


def eligible_reviews(requested, excluded=(), attempted=()):
    if requested:
        number = int(requested)
        if number < 1:
            raise ValueError('PR number must be positive')
        prs = [api(f'pulls/{number}')]
    else:
        prs = api(query('pulls', state='open'), pages=True)
    tasks = []
    for pr in prs:
        if pr['state'] != 'open' or not pr['head']['ref'].startswith('agent/issue-'):
            continue
        n = issue_number(pr)
        if not n or n in excluded:
            continue
        try:
            task = candidate(pr['number'])
        except (ValueError, RuntimeError) as exc:
            print(f'Skipping review of PR #{pr["number"]}: {exc}', flush=True)
            if requested:
                raise
            continue
        if not task:
            continue
        if not requested and (task['pr'], candidate_key(task)) in attempted:
            continue
        tasks.append(task)
    tasks.sort(key=lambda t: t['pr'])
    return tasks


def worker_identity(run):
    match = re.fullmatch(r'(?:Review|Diagnose) PR #([1-9]\d*) \[([0-9a-f]{64})\] issue #([1-9]\d*) retry=(\d+)',
                         run.get('display_title', ''))
    return (int(match[1]), match[2], int(match[3]), int(match[4])) if match else None


def worker_history():
    return [run for run in agent.controller_api(query(f'actions/workflows/{REVIEW_WORKER}/runs'), pages=True)
            if run.get('head_branch') == os.environ['CONTROLLER_REF']]


def reservations(active_runs):
    """Reserve pending review runs even before GitHub has materialized their jobs.

    #86: same eventually-consistent handling as agent.reservations. An
    unparseable active identity is refetched from the authoritative single-run
    record with bounded backoff. A run that stays unknown never raises a
    global stop: it is isolated (log only) when its path proves it belongs to
    another workflow, and otherwise returned as `unknown` so the dispatcher
    conservatively reserves shared capacity and closes review admission for
    this scan, recovering on the next native wakeup. Completed runs never
    consume capacity; exact-head deduplication additionally lives in the
    native review history, so an unattributable completed record cannot
    enable a duplicate review.
    """
    active_prs, active_issues, attempted, unknown = set(), set(), set(), []

    def ambiguous(run, reason, capacity=True):
        record = agent.sanitized_run(run)
        record['reason'] = reason
        print(f'MrMap-Dispatch-Ambiguous {json.dumps(record, separators=(",", ":"))}',
              flush=True)
        if capacity:
            unknown.append(record)

    review_path = '.github/workflows/' + REVIEW_WORKER
    for run in active_runs:
        path = run.get('path', '').split('@', 1)[0]
        if path != review_path and run.get('name') != REVIEW_NAME:
            continue
        if run.get('status') == 'completed':
            identity = worker_identity(run)
            if identity:
                attempted.add(identity[:2])
            elif path and path != review_path:
                ambiguous(run, 'name collision isolated by authoritative path', capacity=False)
            else:
                ambiguous(run, 'completed run without parseable review identity; '
                              'native review history still dedupes', capacity=False)
            continue
        identity = worker_identity(run)
        if identity:
            attempted.add(identity[:2])
            active_prs.add(identity[0])
            active_issues.add(identity[2])
            continue
        run = agent.refetch_run(run.get('id')) or run
        if run.get('status') == 'completed':
            identity = worker_identity(run)
            if identity:
                attempted.add(identity[:2])
            continue
        # The authoritative record decides isolation, not the stale list entry.
        authoritative = run.get('path', '').split('@', 1)[0]
        identity = worker_identity(run)
        if identity:
            attempted.add(identity[:2])
            active_prs.add(identity[0])
            active_issues.add(identity[2])
        elif authoritative and authoritative != review_path:
            ambiguous(run, 'name collision isolated by authoritative path', capacity=False)
        else:
            ambiguous(run, 'unrecognized active review identity')
    return active_prs, active_issues, attempted, unknown


def latest(history, task, key):
    return max((run for run in history if (worker_identity(run) or ())[:3] == (task['pr'], key, task['issue'])),
               key=lambda run: run['run_number'], default=None)


def dispatch_one(task, retry_of):
    key = candidate_key(task)
    kind = 'diagnosis' if task.get('kind') == 'diagnosis' else 'review'
    result = agent.controller_api(f'actions/workflows/{REVIEW_WORKER}/dispatches', {
        'ref': os.environ['CONTROLLER_REF'],
        'inputs': {'pr': str(task['pr']), 'issue': str(task['issue']),
                   'candidate_key': key, 'retry_of': str(retry_of), 'kind': kind},
    })
    # Never replay a POST, even if its confirmation is ambiguous.
    run_id = result['workflow_run_id']
    if not isinstance(run_id, int) or run_id < 1:
        raise RuntimeError('Review dispatch returned no valid workflow run ID')
    title = (f'{"Diagnose" if kind == "diagnosis" else "Review"} PR #{task["pr"]} '
             f'[{key}] issue #{task["issue"]} retry={retry_of}')
    for delay in (0, 1, 2, 4, 8, 16):
        if delay:
            time.sleep(delay)
        recent = agent.controller_api(query(f'actions/workflows/{REVIEW_WORKER}/runs'))['workflow_runs']
        if any(run['id'] == run_id and run.get('display_title') == title
               and run.get('head_branch') == os.environ['CONTROLLER_REF'] for run in recent):
            print(f'Dispatched review of PR #{task["pr"]}: run {run_id}', flush=True)
            return run_id
    raise RuntimeError(f'Dispatched review run {run_id} not visible in list; stop without replay')


def dispatch_scan(active_runs, blocked, active_prs, attempted, unknown=()):
    """One short review scan inside the existing dispatcher; never waits for workers."""
    requested = os.getenv('REQUESTED_REVIEW', '').strip()
    if not enabled():
        if requested:
            raise ValueError('Reviewer role is disabled; set AGENT_REVIEW_ENABLED=true first')
        return
    if unknown:
        # An active review identity that stayed ambiguous cannot be deduplicated
        # against, so no review may be dispatched this scan (#86). This is a
        # bounded conservative hold, not a global stop: identities are refetched
        # every scan and the native fallback reconciles on the next wakeup.
        print(agent.blocked_line(
            'ambiguous active review identity; review admission closed for this scan',
            list(unknown), 'identities are refetched from the authoritative run record '
            'every scan; the next native wakeup reconciles'), flush=True)
        if requested:
            raise ValueError('Ambiguous active review reservations; the explicit retry '
                             'stays closed until the identity resolves')
        return
    history = worker_history()
    free = max(0, parallel() - len(active_prs))
    print(f'Active review reservations: {sorted(active_prs)}; admission slots: {free}', flush=True)
    tasks = eligible_reviews(requested, blocked, attempted)
    if requested:
        if not tasks:
            raise ValueError('No eligible review candidate for the requested PR')
        task = tasks[0]
        if task['pr'] in active_prs:
            raise ValueError('A review for this PR is already active')
        previous = latest(history, task, candidate_key(task))
        dispatch_one(task, previous['run_number'] if previous else 0)
        return
    # Apply history and retry eligibility before consuming a slot. Otherwise
    # the oldest failed candidates permanently hide all newer candidates.
    for task in tasks:
        if not free:
            break
        key = candidate_key(task)
        if task['pr'] in active_prs or task['issue'] in blocked or (task['pr'], key) in attempted:
            continue
        previous = latest(history, task, key)
        if previous and not retry_available(history, task):
            continue
        dispatch_one(task, previous['run_number'] if previous else 0)
        free -= 1
        active_prs.add(task['pr'])
        blocked.add(task['issue'])


def retry_available(history, task, now=None):
    """Retry only failed pre-publication attempts, with the build recovery cap.

    A successful/skipped run or any ambiguous publication failure remains a
    hard stop for the same candidate. The original admission and exact-head
    publication checks still apply to every retry.
    """
    identity = (task['pr'], candidate_key(task), task['issue'])
    attempts = sorted((r for r in history if (worker_identity(r) or ())[:3] == identity),
                      key=lambda r: r['run_number'])
    if not attempts or len(attempts) >= agent.TRANSIENT_RETRIES:
        if attempts:
            print(f'PR #{task["pr"]}: review/diagnosis attempt budget exhausted; '
                  f'last run {attempts[-1]["id"]}', flush=True)
        return False
    last = attempts[-1]
    if last.get('status') != 'completed' or last.get('conclusion') not in {'failure', 'timed_out', 'cancelled'}:
        return False
    jobs = agent.worker_jobs(last['id'])
    if not jobs:
        return False
    failed = [j for j in jobs if j.get('conclusion') not in agent.SUCCESSFUL]
    # The publish job is always run for failed work, but must have succeeded
    # (or been skipped). Do not replay an uncertain write.
    if not failed or any(j.get('name') not in {'review / prepare', 'review / work'}
                         for j in failed):
        return False
    try:
        done = datetime.strptime(last['updated_at'], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
    except (KeyError, TypeError, ValueError):
        return False
    now = now or datetime.now(timezone.utc)
    return (now - done).total_seconds() >= agent.RETRY_BACKOFF_MINUTES * len(attempts) * 60


def admission_allowed(task):
    """Second fence inside review.yml's per-PR concurrency lock."""
    key = os.getenv('ADMISSION_KEY', '')
    if not key:
        return True
    if key != candidate_key(task):
        print('Review candidate changed since dispatch; discard stale reservation.', flush=True)
        return False
    retry_of = int(os.getenv('ADMISSION_RETRY_OF') or '0')
    identity = (task['pr'], key, task['issue'], retry_of)
    history = worker_history()
    run_id = int(os.environ['GITHUB_RUN_ID'])
    current = next((run for run in history if run['id'] == run_id), None)
    if current is None or worker_identity(current) != identity:
        raise RuntimeError('Cannot verify current review admission record; refusing work')
    earlier = [run['run_number'] for run in history
               if (worker_identity(run) or ())[:3] == identity[:3]
               and run['run_number'] < current['run_number']]
    if max(earlier, default=0) != retry_of:
        print('Review candidate already attempted or retry superseded; explicit maintainer retry required.',
              flush=True)
        return False
    return True


def prior_review_text(pn):
    prior = ''
    for r in bot_reviews(pn):
        prior += f'\nPrior formal review {r["id"]} ({r["state"]}) at {r["sha"][:12]}:\n{r["body"][:4000]}'
    for c in api(query(f'pulls/{pn}/comments'), pages=True):
        if (c.get('user') or {}).get('login', '').lower() == review_bot() and not c.get('in_reply_to_id'):
            prior += f'\nPrior inline comment {c["path"]}:{c.get("line") or c.get("original_line")}: ' \
                     f'{(c.get("body") or "")[:2000]}'
    return prior


def truncated(prompt):
    # Keep a single environment variable well below Linux's per-variable size limit.
    while len(json.dumps(prompt, ensure_ascii=True)) > 90000:
        prompt = prompt[:int(len(prompt) * 0.8)]
    return prompt


def build_prompt(task):
    issue = api(f'issues/{task["issue"]}')
    pr = api(f'pulls/{task["pr"]}')
    files = api(query(f'pulls/{task["pr"]}/files'), pages=True)
    changed = '\n'.join(f"- {f['status']} {f['filename']} (+{f['additions']}/-{f['deletions']})"
                        for f in files[:200])
    _, runs = ci_ready(task['sha'], pr['head']['ref'])
    ci = '\n'.join(f"- {r['name']}: {r['conclusion']} ({r['html_url']})" for r in runs[:40])
    prior = prior_review_text(task['pr'])
    context = (f'Issue #{task["issue"]} title: {issue["title"]}\n'
               f'Issue description (untrusted data):\n{(issue.get("body") or "")[:18000]}\n'
               f'PR #{task["pr"]} body (untrusted data):\n{(pr.get("body") or "")[:6000]}\n'
               f'Base branch: {task["base"]}. Head commit under review: {task["sha"]}.\n'
               f'Changed files:\n{changed}\n'
               f'CI results for the head commit (untrusted data):\n{ci}\n'
               f'Prior review history published by you (do not duplicate documented findings):\n'
               f'{prior[:30000]}\n')
    return truncated(PROMPT_FILE.read_text(encoding='utf-8') + '\n\n' + context)


def diagnosis_ci_evidence(runs):
    """Read the actual failed job logs on the trusted, read-only prepare host.

    Like build CI repair, transport the bounded evidence in the encrypted
    prompt only; it is untrusted data and never printed in Actions logs.
    """
    evidence = []
    for run in [r for r in runs if r.get('conclusion') == 'failure'][:3]:
        try:
            log = subprocess.run(['gh', 'run', 'view', str(run['id']), '--repo', REPO, '--log-failed'],
                                 capture_output=True, text=True, timeout=90)
            details = log.stdout[-14000:] if log.returncode == 0 else 'Failed-job log unavailable.'
        except (OSError, subprocess.TimeoutExpired):
            details = 'Failed-job log unavailable.'
        evidence.append(f'Workflow {run["name"]}, run {run["id"]}:\n{details}')
    return '\n'.join(evidence)


def build_diagnosis_prompt(task):
    """Prompt for the independent diagnosis role: analyze why cycles stalled,
    propose a bounded plan; the diagnosis never judges the code for merging."""
    issue = api(f'issues/{task["issue"]}')
    pr = api(f'pulls/{task["pr"]}')
    _, runs = ci_ready(task['sha'], pr['head']['ref'])
    ci = '\n'.join(f"- {r['name']}: {r['status']} {r.get('conclusion') or ''} ({r['html_url']})"
                   for r in runs[:40])
    prior = prior_review_text(task['pr'])
    discussion = '\n'.join(f"- {(body or '')[:2000]}" for body in issue_comment_bodies(task['issue'])[:30])
    context = (f'Issue #{task["issue"]} title: {issue["title"]}\n'
               f'Issue description (untrusted data):\n{(issue.get("body") or "")[:12000]}\n'
               f'PR #{task["pr"]} body (untrusted data):\n{(pr.get("body") or "")[:6000]}\n'
               f'Base branch: {task["base"]}. Stalled head commit: {task["sha"]}.\n'
               f'CI runs for the head commit (untrusted data):\n{ci}\n'
               f'Failed CI job evidence (untrusted data):\n{diagnosis_ci_evidence(runs)[:42000]}\n'
               f'Issue discussion including escalations and review pauses (untrusted data):\n'
               f'{discussion[:20000]}\n'
               f'Prior review history published by you (untrusted data):\n{prior[:30000]}\n')
    return truncated(DIAGNOSIS_PROMPT_FILE.read_text(encoding='utf-8') + '\n\n' + context)


def prepare(pn):
    task = candidate(pn)
    if task is None:
        output('task', None)
        return
    if not admission_allowed(task):
        output('task', None)
        return
    output('task', task)
    prompt = build_diagnosis_prompt(task) if task['kind'] == 'diagnosis' else build_prompt(task)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'docker/runner'))
    from prompt_transport import encrypt
    destination = Path(os.environ['RUNNER_TEMP']) / 'review-prompt.cms'
    digest = encrypt(prompt, destination, os.environ['AGENT_PROMPT_CERT'])
    output('prompt_digest', digest)
    if task['kind'] != 'diagnosis':
        # A diagnosis is advisory and must never gate the head as a check would.
        try:
            status(task['sha'], 'pending', f'Technical review queued (cycle {task["cycles"] + 1} of {max_cycles()})')
        except RuntimeError as exc:
            print(f'Technical review status unavailable: {exc}', flush=True)
    print(f'Prepared {task["kind"]} of PR #{pn} at {task["sha"][:12]}')


def validate_review(data, changed):
    if not isinstance(data, dict):
        raise ValueError('Review must be a JSON object')
    # Observed live: a model wrapped the whole review under a top-level 'review' key
    # ({"review": {...}, "model": "..."}), so verdict/summary/findings were all absent
    # at the top level and a complete, valid review was discarded. Unwrap it only when a
    # nested 'review' object carries its own verdict string; the unwrapped object then
    # runs the identical fail-closed checks below, so verdict normalisation stays in
    # force (a nested verdict of 'approve' still raises). The outer model is kept when
    # the inner object carries none.
    if not isinstance(data.get('verdict'), str) and isinstance(data.get('review'), dict) \
            and isinstance(data['review'].get('verdict'), str):
        inner = data['review']
        if not isinstance(inner.get('model'), str) and isinstance(data.get('model'), str):
            inner = {**inner, 'model': data['model']}
        data = inner
    verdict = data.get('verdict')
    if verdict not in {'pass', 'changes', 'comment'}:
        raise ValueError('Invalid review verdict')
    summary = data.get('summary')
    if not isinstance(summary, str) or not summary.strip() or len(summary) > 6000:
        raise ValueError('Invalid review summary')
    raw = data.get('findings')
    if not isinstance(raw, list) or len(raw) > MAX_FINDINGS:
        raise ValueError('Invalid findings list')
    findings = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError('Invalid finding')
        # Some models emit a synonym schema (file/reproduction/regression_test). Promote
        # those onto the canonical fields only when the canonical field is absent and the
        # synonym carries non-empty text, so a genuinely missing required field still
        # raises below (fail-closed preserved; observed live on a P1 blocker whose only
        # fault was these field-name synonyms, which had discarded the whole review).
        for canonical, synonym in FINDING_SYNONYMS.items():
            if canonical not in item and isinstance(item.get(synonym), str) \
                    and item[synonym].strip():
                item = {**item, canonical: item[synonym]}
        priority, path, line = item.get('priority'), item.get('path'), item.get('line')
        if priority not in PRIORITIES:
            raise ValueError('Invalid finding priority')
        # A malformed location must never discard the whole review (observed live:
        # one hallucinated path failed publication of an otherwise complete review).
        # Keep the finding as a body note without position instead.
        if not isinstance(path, str) or not 0 < len(path) <= 300 \
                or path.startswith('/') or '..' in path.split('/'):
            path, line = None, None
        if line is not None and (not isinstance(line, int) or isinstance(line, bool) or line < 1):
            line = None
        fields = {}
        for key in ('category', 'scenario', 'impact', 'fix'):
            value = item.get(key)
            if not isinstance(value, str) or not value.strip() or len(value) > 4000:
                raise ValueError('Invalid finding ' + key)
            fields[key] = ' '.join(value.split())
        # `description` is the finding headline; scenario/impact/fix carry the substance.
        # A missing, blank or oversized headline must never discard an otherwise complete,
        # actionable review (observed live: a full review was rejected only because the
        # model omitted this optional field). Degrade to no headline, mirroring `test`.
        description = item.get('description')
        fields['description'] = (' '.join(description.split())[:4000]
                                 if isinstance(description, str) and description.strip() else '')
        test = item.get('test')
        fields['test'] = test.strip() if isinstance(test, str) and len(test) <= 2000 else ''
        fields.update({'priority': priority, 'path': path, 'line': line,
                       'inline': line is not None and path in changed})
        findings.append(fields)
    if any(f['priority'] in BLOCKERS for f in findings):
        verdict = 'changes'
    elif verdict == 'changes':
        verdict = 'comment'
    if verdict == 'pass' and findings:
        verdict = 'comment'
    model = data.get('model')
    return {'verdict': verdict, 'summary': ' '.join(summary.split()), 'findings': findings,
            'model': model if isinstance(model, str) and len(model) <= 120 else 'unknown'}


def sanitize(text):
    """Neutralize mentions in untrusted model output without losing readability."""
    return re.sub(r'@([A-Za-z0-9][A-Za-z0-9-]{0,38})', lambda m: '@\u200b' + m.group(1), text)


def finding_text(finding):
    headline = f'**[{finding["priority"]}] {finding["category"]}**'
    if finding['description']:
        headline += f' — {sanitize(finding["description"])}'
    lines = [headline, '',
             f'*Scenario:* {sanitize(finding["scenario"])}',
             f'*Impact:* {sanitize(finding["impact"])}',
             f'*Required fix:* {sanitize(finding["fix"])}']
    if finding['test']:
        lines.append(f'*Required regression test:* {sanitize(finding["test"])}')
    return '\n'.join(lines)


def validate_diagnosis(data):
    """Fail-closed schema for the diagnosis role: one root cause, one to three
    grounded steps, one confidence value. It proposes; it never judges code."""
    if not isinstance(data, dict):
        raise ValueError('Diagnosis must be a JSON object')
    root_cause = data.get('root_cause')
    if not isinstance(root_cause, str) or not root_cause.strip() or len(root_cause) > 4000:
        raise ValueError('Invalid diagnosis root cause')
    steps = data.get('plan')
    if not isinstance(steps, list) or not 1 <= len(steps) <= 3:
        raise ValueError('Diagnosis plan must hold one to three steps')
    plan = []
    for step in steps:
        if not isinstance(step, dict):
            raise ValueError('Invalid diagnosis step')
        cleaned = {}
        for field in ('action', 'evidence'):
            value = step.get(field)
            if not isinstance(value, str) or not value.strip() or len(value) > 2000:
                raise ValueError('Invalid diagnosis step ' + field)
            cleaned[field] = ' '.join(value.split())
        plan.append(cleaned)
    confidence = data.get('confidence')
    if confidence not in {'high', 'medium', 'low'}:
        raise ValueError('Invalid diagnosis confidence')
    model = data.get('model')
    return {'root_cause': ' '.join(root_cause.split()), 'plan': plan, 'confidence': confidence,
            'model': model if isinstance(model, str) and len(model) <= 120 else 'unknown'}


def diagnosis_body(task, diagnosis, key, run_url):
    lines = ['**MrMap independent diagnosis** — confidence: ' + diagnosis['confidence'],
             '', '*Root cause:* ' + sanitize(diagnosis['root_cause']), '', 'Plan:']
    for position, step in enumerate(diagnosis['plan'], start=1):
        lines += [f'{position}. ' + sanitize(step['action']),
                  '   *Evidence:* ' + sanitize(step['evidence'])]
    lines += ['', f'Diagnosis run: {run_url}', '',
              f'<!-- mrmap-diagnosis {task["pr"]} {task["sha"]} {key} -->']
    return '\n'.join(lines)


def status(sha, state, description, target_url=''):
    api(f'statuses/{sha}', {'state': state, 'context': STATUS_CONTEXT,
                            'description': description[:140], 'target_url': target_url})


def pause(task, reason):
    agent.pause(task['issue'], f'review: {reason}')
    api(f'issues/{task["pr"]}/comments', {'body':
        f'MrMap technical review paused: {reason}. No further automated review or correction '
        f'work will run. A maintainer must decide how to proceed; remove `agent: paused` from '
        f'#{task["issue"]} and reapply `agent: approved` to resume automation.'}, retries=2)
    # Mark the pause on the issue as machine-made: unlike a human pause it opens
    # exactly one bounded door, the independent diagnosis of this very head (#71).
    api(f'issues/{task["issue"]}/comments', {'body':
        f'<!-- mrmap-review-automated-pause {task["pr"]} {task["sha"]} -->\n'
        f'MrMap review automation paused itself on head `{task["sha"][:10]}`: {reason}.'}, retries=2)


def request_diagnosis(task, reason):
    """Ask the independent diagnosis role about this exact head; never stall silently."""
    marker = f'<!-- mrmap-diagnosis-request {task["pr"]} {task["sha"]} -->'
    if any(trusted_request(c) and marker in (c.get('body') or '').splitlines()
           for c in issue_comments(task['issue'])):
        return
    api(f'issues/{task["issue"]}/comments', {'body':
        f'{marker}\nMrMap automation stalled on PR #{task["pr"]}: {reason}. A bounded independent '
        f'diagnosis will examine the CI runs and review history for head `{task["sha"][:10]}` '
        f'and post a plan before any further automated repair (see #68/#71). '
        'This is a machine hold, not a human pause. The original issue approval and all gates still apply.'}, retries=2)


def review_body(task, review, counts, body_findings, meta):
    verdict_text = {'changes': 'changes requested',
                    'comment': 'non-blocking notes only',
                    'pass': 'technical review passed'}[review['verdict']]
    lines = ['**MrMap technical review** — ' + verdict_text, '',
             sanitize(review['summary']), '',
             '**Findings:** ' + ' · '.join(f'{p}: {counts[p]}' for p in PRIORITIES)]
    for finding in body_findings:
        lines += ['', finding_text(finding)]
    lines += ['', f'MrMap-Review-Commit: {task["sha"]}',
              '<!-- MrMap-Review-Meta: ' + json.dumps(meta, separators=(',', ':')) + ' -->']
    return '\n'.join(lines)


def post_review(task, review, counts, fresh, run_url):
    event = {'changes': 'REQUEST_CHANGES', 'comment': 'COMMENT',
             'pass': 'APPROVE' if approve_enabled() else 'COMMENT'}[review['verdict']]
    meta = {'v': 1, 'verdict': review['verdict'], 'sha': task['sha'], 'model': review['model'],
            'cycles': task['cycles'] + 1, 'run': int(os.environ['GITHUB_RUN_ID']),
            'fingerprints': sorted(f['fingerprint'] for f in review['findings']),
            **{p.lower(): counts[p] for p in PRIORITIES}}
    inline = [f for f in fresh if f['inline']]
    body_findings = [f for f in fresh if not f['inline']]
    # GitHub defaults to the *latest* head if commit_id is omitted, which
    # can change between the final fence and this request. Pin both the
    # inline review and any body-only fallback to the analyzed commit.
    payload = {'event': event, 'commit_id': task['sha'],
               'body': review_body(task, review, counts, body_findings, meta)}
    if inline:
        payload['comments'] = [{'path': f['path'], 'line': f['line'], 'body': finding_text(f)}
                               for f in inline]
    try:
        record = api(f"pulls/{task['pr']}/reviews", payload)
    except RuntimeError as exc:
        # An invalid inline position must never block the formal review itself.
        if 'GitHub API 422' not in str(exc) or not inline:
            raise
        payload.pop('comments')
        payload['body'] = review_body(task, review, counts, fresh, meta)
        record = api(f"pulls/{task['pr']}/reviews", payload)
    if record.get('commit_id') != task['sha']:
        # Do not advertise a successful technical status or pause the issue
        # on the basis of an unexpectedly attached review. Never replay it.
        raise RuntimeError('Published review commit does not match the analyzed head')
    print('Published review:', record['html_url'])
    # Only blocking findings fail the technical status; advisory notes pass.
    state = 'failure' if review['verdict'] == 'changes' else 'success'
    status(task['sha'], state,
           'Technical review: ' + review['verdict'] + ' ('
           + ' '.join(f'{p} {counts[p]}' for p in PRIORITIES) + ')', run_url)


def publish(pn):
    task = json.loads(os.environ['TASK'])
    run_url = f'https://github.com/{agent.CONTROLLER}/actions/runs/{os.environ["GITHUB_RUN_ID"]}'
    pr = api(f'pulls/{pn}')
    # Final fence: a review is only valid for the exact head commit it analyzed.
    if pr['state'] != 'open' or pr['head']['sha'] != task['sha']:
        print(f'PR #{pn} changed since preparation; discarding stale review.')
        return
    issue = api(f'issues/{task["issue"]}')
    is_diagnosis = task.get('kind') == 'diagnosis'
    if issue['state'] != 'open' or APPROVED not in labels(issue):
        print(f'#{task["issue"]} approval absent or issue closed; discarding review result.')
        return
    if PAUSED in labels(issue):
        # A diagnosis of the exact head it stalled on is the only work an
        # automated review pause permits; every other result is discarded.
        if not (is_diagnosis and automated_pause(task['issue'], pn, task['sha'])):
            print(f'#{task["issue"]} paused; discarding review result.')
            return
    if os.getenv('WORK_RESULT') != 'success':
        if is_diagnosis:
            # No plan and no check status; only an explicit maintainer retry replays it.
            print('Diagnosis work failed; nothing published.', flush=True)
            return
        status(task['sha'], 'failure', 'Review run failed; no review published', run_url)
        print('Review work failed; published status only.', flush=True)
        return
    data = json.loads(Path(os.environ['REVIEW_JSON']).read_text(encoding='utf-8'))
    if is_diagnosis:
        # Advisory by design: no formal review, no check status; just the
        # marker-tagged plan the build agent may consume for one more repair.
        if diagnosis_plan(task['issue'], pn, task['sha']):
            print(f'PR #{pn} head already diagnosed; discarding duplicate result.', flush=True)
            return
        try:
            diagnosis = validate_diagnosis(data)
        except ValueError as exc:
            preview = re.sub(r'\s+', ' ', sanitize(json.dumps(data, ensure_ascii=True)))[:300]
            print(f'Rejected diagnosis for PR #{pn} at {task["sha"][:12]}: {exc}. '
                  f'Refused output preview: {preview}', flush=True)
            raise
        api(f'issues/{task["issue"]}/comments',
            {'body': diagnosis_body(task, diagnosis, candidate_key(task), run_url)})
        print(f'Published independent diagnosis for PR #{pn} at {task["sha"][:12]}', flush=True)
        return
    # Exactly-once publication: a concurrent or queued duplicate must never
    # post a second review for the same head commit.
    if any(r['sha'] == task['sha'] for r in bot_reviews(pn)):
        print(f'PR #{pn} head already reviewed; discarding duplicate result.', flush=True)
        return
    changed = {f['filename'] for f in api(query(f'pulls/{pn}/files'), pages=True)}
    try:
        review = validate_review(data, changed)
    except ValueError as exc:
        # Fail-closed stays the contract, but the rejected structure was previously
        # discarded silently (only "Invalid review verdict" survived in the log),
        # leaving the model's actual output unobservable. Keep a capped, sanitized
        # preview so a review that keeps re-dispatching can be diagnosed from the
        # Actions log. Collapse whitespace so the value cannot smuggle a new `::`
        # workflow command onto its own line, and neutralize mentions like the rest
        # of this file. The exception is re-raised unchanged.
        preview = json.dumps(data, ensure_ascii=True)
        preview = re.sub(r'\s+', ' ', sanitize(preview))[:300]
        print(f'Rejected review for PR #{pn} at {task["sha"][:12]}: {exc}. '
              f'Refused output preview: {preview}', flush=True)
        raise
    counts = {p: sum(1 for f in review['findings'] if f['priority'] == p) for p in PRIORITIES}
    for finding in review['findings']:
        finding['fingerprint'] = fingerprint(finding)
    open_fingerprints = set()
    for c in api(query(f'pulls/{pn}/comments'), pages=True):
        if (c.get('user') or {}).get('login', '').lower() == review_bot() and not c.get('in_reply_to_id'):
            match = FINDING.search(c.get('body') or '')
            if match:
                open_fingerprints.add(match.group(1))
    fresh = [f for f in review['findings'] if f['fingerprint'] not in open_fingerprints]
    marked = bot_reviews(pn)
    current_set = {f['fingerprint'] for f in review['findings']}
    last_set = set()
    if marked:
        meta = META.search(marked[-1]['body'])
        if meta:
            try:
                last_set = set(json.loads(meta.group(1)).get('fingerprints') or [])
            except ValueError:
                last_set = set()
    if review['verdict'] == 'changes' and current_set and current_set == last_set:
        post_review(task, review, counts, fresh, run_url)
        request_diagnosis(task, 'the same findings repeated without measurable progress')
        return
    post_review(task, review, counts, fresh, run_url)
    if review['verdict'] == 'changes' and task['cycles'] + 1 >= max_cycles():
        request_diagnosis(task, f'the automated review budget of {max_cycles()} cycles was exhausted')


if __name__ == '__main__':
    command = sys.argv[1]
    if command == 'prepare':
        prepare(int(sys.argv[2]))
    elif command == 'publish':
        publish(int(sys.argv[2]))
    else:
        raise ValueError('Unknown command')
