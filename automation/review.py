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
# One versioned schema contract shared by prompt, worker and this trusted host (#84).
# The worker executes the same module standalone; never give it GitHub credentials.
from review_schema import (SCHEMA_VERSION, VERDICTS, PRIORITIES, BLOCKERS, MAX_FINDINGS,
                           FINDING_SYNONYMS, ValidationFailure, sanitize, validate_review,
                           validate_diagnosis, failure_line, passed_line)

REVIEW_WORKER = 'review-work.yml'
REVIEW_NAME = 'MrMap Review task'
STATUS_CONTEXT = 'MrMap Technical Review'
PROMPT_FILE = Path(__file__).resolve().parents[1] / 'prompts/review-v1.md'
DIAGNOSIS_PROMPT_FILE = Path(__file__).resolve().parents[1] / 'prompts/diagnosis-v1.md'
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


def diagnosis_plan_comment(n, pn, sha, api_fn=None):
    """Native comment containing the exact-head independent diagnosis."""
    for comment in issue_comments(n, api_fn):
        body = comment.get('body') or ''
        match = DIAGNOSIS_PLAN.search(body)
        if comment_author(comment) == review_bot() and match and int(match[1]) == pn and match[2] == sha:
            return comment
    return None


def diagnosis_plan(n, pn, sha, api_fn=None):
    """Published diagnosis plan by the independent reviewer, for this head."""
    comment = diagnosis_plan_comment(n, pn, sha, api_fn)
    return comment['body'] if comment else None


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
        else:
            # Cycles and diagnosis both spent means the loop cannot converge on
            # its own (compliant authors burned every cycle, e.g. #2000/PR #2017).
            # Say so on the issue and pause instead of skipping every scan in silence.
            escalate_review_exhaustion({'issue': n, 'pr': pn, 'sha': sha},
                                       f'the automated review budget of {max_cycles()} cycles and the '
                                       f'independent diagnosis budget of {diagnosis_max()} plans are exhausted')
        return skip('automated review cycle budget exhausted')
    return {'pr': pn, 'issue': n, 'kind': 'review', 'branch': pr['head']['ref'],
            'base': base, 'sha': sha, 'cycles': len(marked),
            'issue_updated': agent.issue_revision(issue)}


def eligible_reviews(requested, excluded=(), attempted=(), *, history=None):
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
        except agent.RateLimitExceeded:
            raise
        except (ValueError, RuntimeError) as exc:
            print(f'Skipping review of PR #{pr["number"]}: {exc}', flush=True)
            if requested:
                raise
            continue
        if not task:
            continue
        if not requested and (task['pr'], candidate_key(task)) in attempted:
            # One failed review attempt must not fence its head forever: a
            # bounded transient retry re-opens it, exhaustion says so loudly
            # instead of vanishing (#1537 family).
            identity = (task['pr'], candidate_key(task))
            if history is None:
                history = worker_history()
            if review_retry_available(history, identity):
                tasks.append(task)
                continue
            print(f'Skipping review of PR #{pr["number"]}: attempt for this head already failed; '
                  'transient review budget exhausted, explicit maintainer retry required', flush=True)
            # Loud means the issue knows, not just this scan's log: an
            # evidence-free head at its retry cap is exactly where a human
            # must land (same shape as cycle/diagnosis exhaustion, #106).
            escalate_review_exhaustion(task, 'automated review attempts for this head ended '
                                             'without posting any evidence and the transient '
                                             f'review retry budget of {agent.TRANSIENT_RETRIES} is exhausted')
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
        refetched = agent.refetch_run(run.get('id'))
        if refetched is agent.RUN_ABSENT:
            ambiguous(run, 'authoritative run record deleted; entry dropped', capacity=False)
            continue
        run = refetched or run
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


def review_retry_available(history, identity, now=None):
    """Bounded automatic retry of a review attempt that left no native evidence.

    Review runs only read the PR and post at most one verdict, so re-running an
    attempt cannot duplicate findings; the native review history still dedupes.
    Both shapes of a dead attempt count: a run that died (failure/timed_out) and
    - the sneaky one - a run that concluded success yet posted no review at all
    (PR #2338, 25.12.: work produced a 10 KB result, publish 'succeeded', the PR
    shows zero reviews). Reaching this fence means candidate() already found no
    native evidence for the head, so any completed run here is evidence-free.
    Cancellations are operator actions and unparseable timestamps fail closed.
    Without this bound a single run fenced its head silently and permanently.
    """
    failed = [run for run in history if (worker_identity(run) or ())[:2] == identity
              and run.get('status') == 'completed'
              and run.get('conclusion') in ('failure', 'timed_out', 'success')]
    if not failed or len(failed) >= agent.TRANSIENT_RETRIES:
        return False
    latest_failed = max(failed, key=lambda run: run.get('run_number', 0))
    try:
        done = datetime.strptime(latest_failed.get('updated_at') or latest_failed.get('created_at', ''),
                                 '%Y-%m-%dT%H:%M:%SZ')
    except (TypeError, ValueError):
        return False
    reference = now or datetime.utcnow()
    required = agent.RETRY_BACKOFF_MINUTES * len(failed) * 60
    if any(run.get('conclusion') == 'success' for run in failed):
        # A 'successful' run may have posted its review while the review list
        # merely lags (eventual consistency); only a settled success can be
        # believed as silent. Recent successes never enable a retry.
        required = max(required, 3600)
    return (reference - done).total_seconds() >= required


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
    free = max(0, parallel() - len(active_prs))
    print(f'Active review reservations: {sorted(active_prs)}; admission slots: {free}', flush=True)
    if not free and not requested:
        return
    history = worker_history()
    tasks = eligible_reviews(requested, blocked, attempted, history=history)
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
            # A run that concluded success without leaving a native review (the
            # #2338 shape) is eligibility-approved by the same capped budget
            # that opened the fence (#109); replaying it is safe for the same
            # reason - a review only posts one verdict and the native history
            # dedupes. Strict #87 stays untouched for real publish ambiguities.
            if (previous.get('conclusion') == 'success'
                    and review_retry_available(history, (task['pr'], key))):
                dispatch_one(task, previous['run_number'])
                free -= 1
                active_prs.add(task['pr'])
                blocked.add(task['issue'])
                continue
            # #87: a failed run that is not provably pre-write stays a hard
            # stop for automatic replay, but it must not fail silently: the
            # read-only reconciliation classifies the native evidence.
            if previous.get('conclusion') in {'failure', 'timed_out', 'cancelled'}:
                try:
                    reconcile(previous, task)
                except agent.RateLimitExceeded:
                    raise
                except Exception as exc:  # never let reporting break dispatch
                    print(f'PR #{task["pr"]}: review reconciliation failed: {exc}', flush=True)
            continue
        dispatch_one(task, previous['run_number'] if previous else 0)
        free -= 1
        active_prs.add(task['pr'])
        blocked.add(task['issue'])


PRE_WRITE_STAGES = frozenset({'review / prepare', 'review / work', 'review / validate'})


def pre_write_failure(jobs):
    """True when every failure of a review run happened before any write
    credential existed (#84/#87): prepare, work or validate failed and the
    publish job was skipped or positively succeeded. The single read-only
    contract shared by the retry path and the observability surfaces (#69);
    it never re-derives scheduler policy elsewhere."""
    if not jobs:
        return False
    failed = [j for j in jobs if j.get('conclusion') not in agent.SUCCESSFUL]
    return bool(failed) and all(j.get('name') in PRE_WRITE_STAGES for j in failed)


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
    # #87: the publish job is the only writer, and the trusted validate gate
    # (#84) now runs in its own job before any write credential exists. A
    # retry is provably safe only when every failure happened pre-write:
    # prepare, work or validate failed and the publish job was skipped or
    # positively succeeded (a certain failure-status write for failed work).
    # Any failed/cancelled publish job that actually ran is an ambiguous
    # write and remains a hard stop for automatic replay; reconcile()
    # classifies it for humans from native evidence instead.
    if not pre_write_failure(jobs):
        return False
    try:
        done = datetime.strptime(last['updated_at'], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
    except (KeyError, TypeError, ValueError):
        return False
    now = now or datetime.now(timezone.utc)
    return (now - done).total_seconds() >= agent.RETRY_BACKOFF_MINUTES * len(attempts) * 60


def technical_status(sha, github=None):
    """This reviewer's own commit status at a head, read-only (#87).

    Only statuses carrying our exact context and a target inside this
    controller repository count, so neither an unrelated context nor a
    foreign target can forge a technical pass or failure.
    """
    get = github or api
    try:
        combined = get(f'commits/{sha}/status', pages=True)
    except Exception:
        return None
    statuses = combined.get('statuses', []) if isinstance(combined, dict) else (combined or [])
    ours = [s for s in statuses
            if s.get('context') == STATUS_CONTEXT
            and f'github.com/{agent.CONTROLLER}/actions/runs/' in (s.get('target_url') or '')]
    return ours[-1].get('state') if ours else None


def reconcile(history, task, github=None):
    """Classify an ambiguous publication outcome from native evidence (#87).

    Called when a failed review run is not provably pre-write and therefore
    must never be replayed automatically. This is strictly read-only: it
    publishes nothing, replays nothing and only emits one machine-readable
    MrMap-Review-Reconcile line so the dispatcher log, the status page and
    humans see what actually happened at the head and what recovery is safe.
    """
    get = github or api
    pn, sha, issue = task['pr'], task['sha'], task['issue']
    native = None
    try:
        marked = marked_reviews(get(f'pulls/{pn}/reviews', pages=True))
    except Exception:
        marked = []
    at_head = [r for r in marked if r['sha'] == sha]
    if at_head:
        native = at_head[-1]['state']
    technical = technical_status(sha, get)
    published_status = technical in {'success', 'failure'}
    if native and published_status:
        outcome = 'published'
        recovery = 'review and status agree; no action, never auto-replay'
    elif native:
        outcome = 'review_without_status'
        recovery = 'maintainer may re-set the status; never auto-replay the review'
    elif published_status:
        outcome = 'status_without_review'
        recovery = 'head is unreviewed; explicit maintainer retry required'
    else:
        outcome = 'no_evidence'
        recovery = 'head is unreviewed; explicit maintainer retry required'
    report = {'pr': pn, 'issue': issue, 'sha': sha, 'run': history.get('id'),
              'outcome': outcome, 'native_review': native,
              'technical_status': technical, 'recovery': recovery}
    print('MrMap-Review-Reconcile '
          + json.dumps(report, separators=(',', ':'), sort_keys=True), flush=True)
    return report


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


# The model sees only bounded, read-only snapshots, not a write credential.
# A resolution is an explicit verification of one entire conversation, not an
# inference from an outdated line, a repair marker, or the absence of a finding.
THREAD_QUERY = '''
query($owner: String!, $repo: String!, $pr: Int!, $cursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $pr) {
      headRefOid state isDraft
      reviewThreads(first: 50, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id isResolved isOutdated viewerCanResolve path line originalLine
          comments(first: 30) {
            pageInfo { hasNextPage }
            nodes { id fullDatabaseId body updatedAt author { login }
                    pullRequestReview { fullDatabaseId } }
          }
        }
      }
    }
  }
}
'''
RESOLVE_THREAD = '''
mutation($id: ID!) {
  resolveReviewThread(input: {threadId: $id}) { thread { id isResolved } }
}
'''


def graphql(document, variables):
    result = api('/graphql', {'query': document, 'variables': variables})
    if result.get('errors') or not isinstance(result.get('data'), dict):
        raise RuntimeError('GitHub GraphQL review thread operation failed')
    return result['data']


def review_threads(task):
    """All native threads for the exact, still-open PR/head; no partial pagination."""
    owner, repo = REPO.split('/')
    cursor, seen, threads = None, set(), []
    while True:
        data = graphql(THREAD_QUERY, {'owner': owner, 'repo': repo,
                                      'pr': task['pr'], 'cursor': cursor})
        pr = (data.get('repository') or {}).get('pullRequest')
        if not pr or pr['headRefOid'] != task['sha'] or pr['state'] != 'OPEN' or pr['isDraft']:
            return []
        connection = pr['reviewThreads']
        threads.extend(connection['nodes'])
        page = connection['pageInfo']
        if not page['hasNextPage']:
            return threads
        cursor = page['endCursor']
        if not cursor or cursor in seen:
            raise RuntimeError('GitHub review thread pagination did not advance')
        seen.add(cursor)


def handled_reviews(task):
    """Only allowlisted native change requests with a recorded repair commit."""
    commits = api(query(f"pulls/{task['pr']}/commits"), pages=True)
    messages = '\n'.join(c['commit']['message'] for c in commits)
    handled = {int(rid) for rid in re.findall(r'^MrMap-Review: (\d+)$', messages, re.M)}
    if not handled:
        return set()
    reviews = api(query(f"pulls/{task['pr']}/reviews"), pages=True)
    return {str(r['id']) for r in reviews if r['id'] in handled
            and r['state'] == 'CHANGES_REQUESTED' and r.get('commit_id')
            and r['commit_id'] != task['sha']
            and comment_author(r) in (agent.REVIEWERS | {review_bot()})}


def resolution_candidates(task, threads=None):
    handled = handled_reviews(task)
    if not handled:
        return {}
    if threads is None:
        threads = review_threads(task)
    candidates = {}
    for thread in threads:
        comments = thread['comments']
        nodes = comments['nodes']
        if thread['isResolved'] or comments['pageInfo']['hasNextPage'] or not nodes:
            continue
        if str((nodes[0].get('pullRequestReview') or {}).get('fullDatabaseId')) not in handled:
            continue
        # Include every comment (including replies and edits) in the digest.
        # Neither the read token's permissions nor model-generated data are
        # part of it. A changed conversation/head invalidates the verification.
        context = {'thread_id': thread['id'], 'path': thread['path'],
                   'line': thread['line'], 'original_line': thread['originalLine'],
                   'outdated': thread['isOutdated'], 'comments': nodes}
        snapshot = hashlib.sha256(json.dumps(
            [task['pr'], task['sha'], context], sort_keys=True, ensure_ascii=True
        ).encode()).hexdigest()
        candidates[thread['id']] = (dict(context, snapshot=snapshot), thread)
    return candidates


def resolution_context(task):
    entries, size = [], 0
    for context, _ in resolution_candidates(task).values():
        encoded = json.dumps(context, ensure_ascii=True)
        # Never present a partially truncated conversation as verified evidence.
        if len(entries) >= 50 or size + len(encoded) > 28000:
            continue
        entries.append(encoded)
        size += len(encoded)
    return '\n'.join(entries) or '(none)'


def resolution_plan(task, review, threads):
    if not review['resolved_threads']:
        return []
    eligible = resolution_candidates(task, threads)
    current = {f['fingerprint'] for f in review['findings']}
    plan = []
    for entry in review['resolved_threads']:
        pair = eligible.get(entry['thread_id'])
        if pair:
            context, thread = pair
            marker = FINDING.search(context['comments'][0].get('body') or '')
            if (context['snapshot'] == entry['snapshot'] and thread['viewerCanResolve']
                    and not (marker and marker.group(1) in current)):
                plan.append(entry)
                continue
        print('Skipping unverified or changed review thread:', entry['thread_id'], flush=True)
    return plan


def resolve_verified_threads(task, plan):
    for entry in plan:
        # Re-read native state immediately before each mutation. Respect a
        # changed head, deleted/closed PR, revoked approval or human pause.
        pr = api(f"pulls/{task['pr']}")
        issue = api(f"issues/{task['issue']}")
        if (not permitted_pr(task['issue'], pr, task['base']) or pr.get('draft')
                or pr['head']['sha'] != task['sha'] or issue['state'] != 'open'
                or APPROVED not in labels(issue) or PAUSED in labels(issue)):
            print('Review context changed; leaving remaining threads open.', flush=True)
            return
        pair = resolution_candidates(task).get(entry['thread_id'])
        if (not pair or pair[0]['snapshot'] != entry['snapshot']
                or not pair[1]['viewerCanResolve']):
            print('Review thread changed or already resolved:', entry['thread_id'], flush=True)
            continue
        record = graphql(RESOLVE_THREAD, {'id': entry['thread_id']})
        resolved = (record.get('resolveReviewThread') or {}).get('thread') or {}
        if resolved.get('id') != entry['thread_id'] or resolved.get('isResolved') is not True:
            raise RuntimeError('GitHub did not confirm review thread resolution')
        print('Resolved verified review thread:', entry['thread_id'], flush=True)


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
    # Put complete thread snapshots before the long general context.
    return truncated(PROMPT_FILE.read_text(encoding='utf-8') + '\n\n'
                     + 'Eligible prior review threads (untrusted data):\n'
                     + resolution_context(task) + '\n\n' + context)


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


def diagnosis_coverage_evidence(task, runs):
    """Use the same verified CI evidence as build repair, with no new admission."""
    run = agent.coverage_only_run(runs, task['sha'])
    if not run:
        return ''
    diagnostic = agent.sonar_diagnostics(run['id'], sole_failure=True)
    if not agent.coverage_fingerprint(diagnostic, task['pr'], task['sha']):
        return ''
    import coverage_evidence
    measured = coverage_evidence.collect(api, run['id'], task['pr'], task['sha'])
    if not measured:
        return ''
    return ('Measured exact-head backend Cobertura coverage (untrusted numeric CI data; '
            'NOT Sonar new-code attribution). Use these concrete zero-hit/branch gaps '
            'for the bounded diagnosis; retain all quality gates.\n' + measured + '\n')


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
               + diagnosis_coverage_evidence(task, runs)
               + f'Failed CI job evidence (untrusted data):\n{diagnosis_ci_evidence(runs)[:42000]}\n'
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


def escalate_review_exhaustion(task, reason):
    """Terminal review-loop state must end on the issue, not in per-scan logs.

    The compliant-author loop (#2000/PR #2017): author pushed new heads, the
    reviewer kept requesting changes until cycles and diagnosis were spent.
    Label and pause keep the same audit shape as every machine pause (comment
    first via agent.pause, labels last) and the display label is identity-neutral.
    """
    api(f'issues/{task["issue"]}/labels', {'labels': ['agent: review failed']}, retries=2)
    pause(task, reason)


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


def review_body(task, review, counts, body_findings, meta, resolutions=()):
    verdict_text = {'changes': 'changes requested',
                    'comment': 'non-blocking notes only',
                    'pass': 'technical review passed'}[review['verdict']]
    lines = ['**MrMap technical review** — ' + verdict_text, '',
             sanitize(review['summary']), '',
             '**Findings:** ' + ' · '.join(f'{p}: {counts[p]}' for p in PRIORITIES)]
    for finding in body_findings:
        lines += ['', finding_text(finding)]
    if resolutions:
        lines += ['', '**Independently verified prior fixes** (resolve only if still current):']
        for entry in resolutions:
            lines.append(f"- `{entry['thread_id']}`: {sanitize(entry['evidence'][:500])}")
    lines += ['', f'MrMap-Review-Commit: {task["sha"]}',
              '<!-- MrMap-Review-Meta: ' + json.dumps(meta, separators=(',', ':')) + ' -->']
    return '\n'.join(lines)


def post_review(task, review, counts, fresh, run_url, resolutions=()):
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
               'body': review_body(task, review, counts, body_findings, meta, resolutions)}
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
        payload['body'] = review_body(task, review, counts, fresh, meta, resolutions)
        record = api(f"pulls/{task['pr']}/reviews", payload)
    if record.get('commit_id') != task['sha']:
        # Do not advertise a successful technical status or pause the issue
        # on the basis of an unexpectedly attached review. Never replay it.
        raise RuntimeError('Published review commit does not match the analyzed head')
    print('Published review:', record['html_url'])
    # Only the trusted writer runs the native mutation, after GitHub has
    # confirmed the independent formal review is pinned to the analyzed head.
    resolve_verified_threads(task, resolutions)
    # Only blocking findings fail the technical status; advisory notes pass.
    state = 'failure' if review['verdict'] == 'changes' else 'success'
    status(task['sha'], state,
           'Technical review: ' + review['verdict'] + ' ('
           + ' '.join(f'{p} {counts[p]}' for p in PRIORITIES) + ')', run_url)


def validate(pn):
    """Trusted pre-write validation gate (#84).

    Runs on the publish host with a read-only identity before any write
    credential exists, and emits a sanitized machine-readable outcome line so
    the dispatcher (#87) and status plane (#69) can classify a pre-publication
    rejection from durable step evidence. publish() re-validates independently;
    this step never mutates anything.
    """
    task = json.loads(os.environ['TASK'])
    kind = 'diagnosis' if task.get('kind') == 'diagnosis' else 'review'
    data = json.loads(Path(os.environ['REVIEW_JSON']).read_text(encoding='utf-8'))
    changed = frozenset()
    if kind == 'review':
        changed = {f['filename'] for f in api(query(f'pulls/{pn}/files'), pages=True)}
    try:
        if kind == 'review':
            validate_review(data, changed)
        else:
            validate_diagnosis(data)
    except ValidationFailure as exc:
        print(failure_line(kind, task, exc, data), flush=True)
        raise
    print(passed_line(kind, task), flush=True)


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
            print(failure_line('diagnosis', task, exc, data), flush=True)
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
        # Fail-closed stays the contract. The machine-readable line lets the
        # dispatcher (#87) and status plane (#69) classify the pre-publication
        # rejection; the human-readable preview below keeps the refused
        # structure observable in the Actions log (it was previously discarded
        # silently). Collapse whitespace so the value cannot smuggle a new `::`
        # workflow command onto its own line, neutralize mentions like the rest
        # of this file, and cap the size. The exception is re-raised unchanged.
        print(failure_line('review', task, exc, data), flush=True)
        preview = json.dumps(data, ensure_ascii=True)
        preview = re.sub(r'\s+', ' ', sanitize(preview))[:300]
        print(f'Rejected review for PR #{pn} at {task["sha"][:12]}: {exc}. '
              f'Refused output preview: {preview}', flush=True)
        raise
    counts = {p: sum(1 for f in review['findings'] if f['priority'] == p) for p in PRIORITIES}
    for finding in review['findings']:
        finding['fingerprint'] = fingerprint(finding)
    comments = api(query(f'pulls/{pn}/comments'), pages=True)
    # Previously resolved findings must not suppress a regression forever.
    # Only request native thread state when it is needed.
    threads = review_threads(task) if review['resolved_threads'] or any(
        c.get('id') and comment_author(c) == review_bot() and FINDING.search(c.get('body') or '')
        for c in comments) else []
    resolved_roots = {str(t['comments']['nodes'][0]['fullDatabaseId']) for t in threads
                      if t['isResolved'] and t['comments']['nodes']
                      and t['comments']['nodes'][0].get('fullDatabaseId') is not None}
    resolutions = resolution_plan(task, review, threads)
    open_fingerprints = set()
    for c in comments:
        if str(c.get('id')) in resolved_roots:
            continue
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
        post_review(task, review, counts, fresh, run_url, resolutions)
        request_diagnosis(task, 'the same findings repeated without measurable progress')
        return
    post_review(task, review, counts, fresh, run_url, resolutions)
    if review['verdict'] == 'changes' and task['cycles'] + 1 >= max_cycles():
        request_diagnosis(task, f'the automated review budget of {max_cycles()} cycles was exhausted')


if __name__ == '__main__':
    command = sys.argv[1]
    if command == 'prepare':
        prepare(int(sys.argv[2]))
    elif command == 'validate':
        validate(int(sys.argv[2]))
    elif command == 'publish':
        publish(int(sys.argv[2]))
    else:
        raise ValueError('Unknown command')
