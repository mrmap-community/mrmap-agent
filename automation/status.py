"""Read controller jobs and reconcile GitHub issue labels / Project 3. No agent execution."""
import datetime as dt
import json
import os
import re
import subprocess
import time
from urllib.parse import quote

from agent import (REPO, OWNER, APPROVED, PAUSED, DISPLAY_LABELS, RUNNER_LABELS,
                   ADOPTED_PRS, task_branch, permitted_pr, is_agent_runner, worker_jobs,
                   RateLimitExceeded, DISPATCH_TITLE)
import review as review_role
from review import META, MARKER, STATUS_CONTEXT, review_bot, REVIEW_LABELS

CONTROLLER = OWNER + '/mrmap-agent'
DRY = os.environ.get('DRY_RUN', 'true') == 'true'
FIELDS = {
    'Status': 'PVTSSF_lADOBLiEJM4Br1btzhqGPrs',
    'Development Phase': 'PVTSSF_lADOBLiEJM4Br1btzhqGPxc',
    'Agent Status': 'PVTSSF_lADOBLiEJM4Br1btzhqGPy0',
    'Agent Runner': 'PVTF_lADOBLiEJM4Br1btzhsWkzc',
    'Agent Run': 'PVTF_lADOBLiEJM4Br1btzhsWk0s',
}
OPTIONS = {
    'queued': ('f75ad846', 'fa979413', '56069303'),
    'working': ('47fc9ee4', '25859316', '258d17e2'),
    'validating': ('47fc9ee4', '25859316', '258d17e2'),
    'repairing': ('47fc9ee4', '25859316', '258d17e2'),
    'awaiting CI': ('ec548c39', '7438f164', '258d17e2'),
    'review': ('ec548c39', '7438f164', 'fb53d840'),
    'changes requested': ('ec548c39', '7438f164', 'fb53d840'),
    'technical review passed': ('ec548c39', '7438f164', 'fb53d840'),
    'ready for human review': ('ec548c39', '7438f164', 'fb53d840'),
    'review failed': ('4bc65d71', 'a05f98f9', 'eab3d339'),
    'ci failed': ('ec548c39', '7438f164', '56069303'),
    'failed': ('4bc65d71', 'a05f98f9', 'eab3d339'),
    'paused': ('4bc65d71', 'a05f98f9', 'eab3d339'),
    'approved': ('f75ad846', 'fa979413', '56069303'),
    'done': ('98236657', 'b53497f1', 'fb53d840'),
}
ACTIVE = {'queued', 'working', 'validating', 'repairing', 'awaiting CI'}


def run_api(cmd, *, read_only=False, **kwargs):
    """Retry transient server failures for reads only, never replay mutations."""
    for attempt in range(3 if read_only else 1):
        result = subprocess.run(cmd, text=True, capture_output=True, **kwargs)
        if result.returncode and 'rate limit' in result.stderr.lower():
            raise RateLimitExceeded('GitHub API rate limited; stop reconciliation until next scheduled scan')
        if not result.returncode or not re.search(r'HTTP (502|503|504|500|429)\b', result.stderr):
            return result
        if attempt < 2 and read_only:
            print(f'Temporary GitHub API failure; retry {attempt + 1}/2', flush=True)
            time.sleep(2 ** (attempt + 1))
    return result


def gh(*args, controller=False, paginate=False):
    env = dict(os.environ)
    if controller:
        env['GH_TOKEN'] = env['CONTROLLER_TOKEN']
    cmd = ['gh', 'api', *args]
    if paginate:
        cmd += ['--paginate', '--slurp']
    result = run_api(cmd, env=env, read_only=len(args) == 1)
    if result.returncode:
        raise RuntimeError(f'GitHub API failed: {args[0]}: {result.stderr[:500]}')
    return json.loads(result.stdout) if result.stdout.strip() else None


def gql(query, variables):
    result = run_api(['gh', 'api', 'graphql', '--input', '-'],
                     input=json.dumps({'query': query, 'variables': variables}),
                     read_only=query.lstrip().startswith('query'))
    if result.returncode:
        raise RuntimeError('Project GraphQL: ' + result.stderr[:500])
    result = json.loads(result.stdout)
    if result.get('errors'):
        raise RuntimeError(str(result['errors'])[:500])
    return result['data']


def pages(path, key, controller=False):
    return [item for page in gh(path, controller=controller, paginate=True)
            for item in page[key]]


def rest_pages(path, controller=False):
    """Paginated REST endpoints whose response is a bare JSON list."""
    return [item for page in gh(path, controller=controller, paginate=True) for item in page]


def task_groups(run, jobs):
    groups = {}
    direct = re.fullmatch(r'Process issue #(\d+)(?: \[[0-9a-f]{64}\] retry=\d+)?', run.get('display_title', ''))
    for job in jobs:
        match = re.fullmatch(r'task \((\d+)\) / (.+)', job['name'])
        if match:
            n, phase = int(match[1]), match[2]
        elif direct:
            n, phase = int(direct[1]), job['name'].removeprefix('task / ')
        else:
            continue
        groups.setdefault(n, {})[phase] = job
    if direct and not groups and run.get('status') != 'completed':
        groups[int(direct[1])] = {}
    return groups


def phase_of(jobs):
    """Use actual job state; an active direct run may not have jobs yet."""
    if not jobs:
        return 'queued', ''
    for name, phase in [('repair', 'repairing'), ('recheck', 'validating'),
                        ('preflight', 'validating'), ('work', 'working'),
                        ('publish', 'validating')]:
        job = jobs.get(name, {})
        if job.get('status') == 'in_progress':
            runner = job.get('runner_name') or ''
            return phase, runner if is_agent_runner(runner) else ''
    if any(j.get('status') in {'queued', 'waiting', 'pending', 'requested'}
           for j in jobs.values()):
        return 'queued', ''
    if jobs.get('publish', {}).get('conclusion') == 'success':
        return 'published', ''
    if any(j.get('conclusion') in {'failure', 'timed_out', 'action_required'}
           for j in jobs.values()):
        return 'failed', ''
    if any(j.get('conclusion') == 'cancelled' for j in jobs.values()):
        return 'cancelled', ''
    if jobs.get('work', {}).get('conclusion') == 'success':
        return 'validating', ''
    if jobs.get('prepare', {}).get('status') in {'in_progress', 'queued'}:
        return 'queued', ''
    return None, ''


def current_job_link(run, jobs):
    """Prefer the actual active job to the enclosing matrix run."""
    for name in ('repair', 'recheck', 'preflight', 'work', 'publish', 'prepare'):
        job = jobs.get(name, {})
        if job.get('status') == 'in_progress' and job.get('html_url'):
            return job['html_url']
    return run['html_url']


def discover_tasks():
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2)).strftime('%Y-%m-%dT%H:%M:%SZ')
    runs = {}
    for workflow in ('agent.yml', 'task.yml', 'agent-work.yml'):
        endpoint = f'repos/{CONTROLLER}/actions/workflows/{workflow}/runs?per_page=100'
        for suffix in ('&created=' + quote('>=' + since), '&status=in_progress',
                       '&status=queued', '&status=pending', '&status=waiting', '&status=requested'):
            for run in pages(endpoint + suffix, 'workflow_runs', controller=True):
                runs[run['id']] = run
    tasks = {}
    # Newest first. Dispatcher runs never contain task state. Direct runs
    # have a known issue identity, so older completed runs cannot supersede
    # an already observed task; still inspect older active runs and all
    # legacy matrix runs (which can contain multiple issues).
    for run in sorted(runs.values(), key=lambda r: r['id'], reverse=True):
        if run.get('display_title') == DISPATCH_TITLE:
            continue
        direct = re.fullmatch(r'Process issue #(\d+)(?: \[[0-9a-f]{64}\] retry=\d+)?',
                              run.get('display_title', ''))
        if direct and run['status'] == 'completed' and int(direct[1]) in tasks:
            continue
        jobs = pages(f'repos/{CONTROLLER}/actions/runs/{run["id"]}/jobs?per_page=100',
                     'jobs', controller=True)
        for n, group in task_groups(run, jobs).items():
            phase, runner = phase_of(group)
            if not phase:
                continue
            if run['status'] == 'completed' and phase in ACTIVE:
                phase, runner = 'cancelled' if run['conclusion'] == 'cancelled' else 'failed', ''
            active = run['status'] != 'completed' and phase in ACTIVE
            previous = tasks.get(n)
            if previous and (previous[3] or not active):
                continue
            # The completion time lets a recorded failure be reconciled with
            # newer CI evidence for the current head (see resolve_phase).
            tasks[n] = (phase, runner, current_job_link(run, group), active,
                        run.get('updated_at') or '')
    return tasks


def project_items():
    query = '''query($cursor:String){organization(login:"mrmap-community"){
      projectV2(number:3){id items(first:100,after:$cursor){pageInfo{hasNextPage endCursor}
        nodes{id content{... on Issue{number repository{nameWithOwner}}}
        status:fieldValueByName(name:"Status"){... on ProjectV2ItemFieldSingleSelectValue{optionId}}
        development:fieldValueByName(name:"Development Phase"){... on ProjectV2ItemFieldSingleSelectValue{optionId}}
        agent:fieldValueByName(name:"Agent Status"){... on ProjectV2ItemFieldSingleSelectValue{optionId}}
        runner:fieldValueByName(name:"Agent Runner"){... on ProjectV2ItemFieldTextValue{text}}
        run:fieldValueByName(name:"Agent Run"){... on ProjectV2ItemFieldTextValue{text}}
        }}}}}'''
    items, cursor = {}, None
    while True:
        project = gql(query, {'cursor': cursor})['organization']['projectV2']
        for item in project['items']['nodes']:
            content = item.get('content') or {}
            if (content.get('repository') or {}).get('nameWithOwner') == REPO:
                items[content['number']] = item
        page = project['items']['pageInfo']
        if not page['hasNextPage']:
            return project['id'], items
        cursor = page['endCursor']


def mutate_field(project, item, name, value, old):
    if old == value:
        return
    print(f'  {name}: {old!r} -> {value!r}')
    if DRY:
        return
    variables = {'p': project, 'i': item, 'f': FIELDS[name]}
    if value is None:
        gql('mutation($p:ID!,$i:ID!,$f:ID!){clearProjectV2ItemFieldValue(input:{projectId:$p,itemId:$i,fieldId:$f}){projectV2Item{id}}}', variables)
    else:
        variables['v'] = {'text': value} if name in ('Agent Runner', 'Agent Run') else {'singleSelectOptionId': value}
        gql('mutation($p:ID!,$i:ID!,$f:ID!,$v:ProjectV2FieldValue!){updateProjectV2ItemFieldValue(input:{projectId:$p,itemId:$i,fieldId:$f,value:$v}){projectV2Item{id}}}', variables)


def open_pr(n):
    """The single permitted open PR of the task branch, or None.

    A draft PR, a foreign head or an ambiguous adopted/legacy pair carries
    no agent evidence and never contributes to readiness."""
    branch = task_branch(n)
    prs = gh(f'repos/{REPO}/pulls?state=open&head={quote(OWNER + ":" + branch)}')
    if n in ADOPTED_PRS and branch != f'agent/issue-{n}':
        if gh(f'repos/{REPO}/pulls?state=open&head={quote(OWNER + ":agent/issue-" + str(n))}'):
            return None
    if (len(prs) != 1 or prs[0].get('draft')
            or not permitted_pr(n, prs[0], prs[0]['base']['ref'])):
        return None
    return prs[0]


def head_ci_runs(pr):
    """Latest push/pull_request run per workflow and event for the exact head."""
    runs = pages(f'repos/{REPO}/actions/runs?head_sha={pr["head"]["sha"]}&per_page=100',
                 'workflow_runs')
    latest = {}
    for run in sorted(runs, key=lambda r: r['id'], reverse=True):
        if run.get('event') in ('push', 'pull_request'):
            latest.setdefault((run['workflow_id'], run['event']), run)
    return list(latest.values())


def pr_phase(n):
    pr = open_pr(n)
    if pr is None:
        return None
    return ci_phase(head_ci_runs(pr))


def reconcile_failure(n, at):
    """Reconcile a recorded task failure with the current PR head (#69).

    Only CI evidence for the exact current head created after the failed
    run supersedes it. Returns the current CI phase when the failure is
    stale, or None when it still describes the head: no permitted PR, no
    recorded failure time, or no newer runs (failure on the current head)."""
    pr = open_pr(n)
    if pr is None or not at:
        return None
    runs = head_ci_runs(pr)
    # A newer run proves the worker record is stale, but is not proof that
    # every other workflow on the same head succeeded. Reconcile against
    # the complete latest-per-workflow set, never just the newer subset.
    if not any((run.get('created_at') or '') > at for run in runs):
        return None
    return ci_phase(runs)


def ci_phase(runs):
    runs = list(runs)
    if not runs or any(r['status'] != 'completed' for r in runs):
        return 'awaiting CI'
    if any(r['conclusion'] not in ('success', 'neutral', 'skipped') for r in runs):
        return 'ci failed'
    return 'review'


def review_state(n):
    """Derive the technical review state of the issue's PR from native review data."""
    pr = open_pr(n)
    if pr is None:
        return None
    sha = pr['head']['sha']
    # Only the newest non-dismissed review for the exact current head counts.
    for r in sorted(rest_pages(f'repos/{REPO}/pulls/{pr["number"]}/reviews?per_page=100'),
                    key=lambda r: (r.get('submitted_at') or '', r['id']), reverse=True):
        if (r.get('user') or {}).get('login', '').lower() != review_bot():
            continue
        body = r.get('body') or ''
        marker = MARKER.search(body)
        if (not marker or marker.group(1) != sha or r.get('commit_id') != sha
                or r.get('state') == 'DISMISSED'):
            continue
        if r['state'] == 'CHANGES_REQUESTED':
            return 'changes requested'
        if r['state'] == 'APPROVED':
            return 'ready for human review'
        meta = META.search(body)
        if meta:
            try:
                data = json.loads(meta.group(1))
                if data.get('sha') == sha:
                    if data.get('verdict') == 'changes':
                        return 'changes requested'
                    if (data.get('verdict') == 'pass' and data.get('p0') == 0
                            and data.get('p1') == 0):
                        return 'ready for human review'
                    # P0/P1 are blockers in review.validate_review; P2/P3
                    # notes belong to the human gate, not a terminal agent state.
                    if (data.get('verdict') == 'comment' and data.get('p0') == 0
                            and data.get('p1') == 0):
                        return 'ready for human review'
            except ValueError:
                pass
        # Unknown or inconsistent metadata is not evidence of a successful
        # technical review and must not enter the human queue.
        return 'review failed'
    # No current review: a failed technical status explains an interrupted review.
    for s in gh(f'repos/{REPO}/commits/{sha}/statuses?per_page=100'):
        if s.get('context') == STATUS_CONTEXT:
            return 'review failed' if s['state'] == 'failure' else None
    return None


def apply_review(phase, review_phase):
    """Merge the review verdict into the CI phase without hiding a gate."""
    # A positive review must never hide failed, pending or missing CI.
    if review_phase in {'ready for human review', 'technical review passed'} and phase != 'review':
        # The project's Ready for human view includes both labels. Keep
        # positive review evidence out of that view until CI is green.
        review_phase = None
    if review_phase and phase in ('approved', 'review'):
        phase = review_phase
    return phase, review_phase


def resolve_phase(n, task, state, labels):
    """Board phase and review phase, reconciled with current PR evidence.

    Explicit human states always win: closed is done, a paused label is
    paused. A recorded task failure only stands while the current head has
    no newer CI evidence; stale failures are replaced by the phases the
    head shows today. Readiness never comes from this function alone:
    pr_phase requires a permitted non-draft PR and open required CI, and
    apply_review keeps failed, pending or missing CI unready."""
    if state == 'closed':
        phase, review_phase = 'done', None
    else:
        phase, runner, link, active, at = task or ('approved', '', None, False, '')
        if PAUSED in labels:
            phase, review_phase = 'paused', None
        elif active:
            review_phase = None
        elif phase == 'failed':
            stale = reconcile_failure(n, at)
            phase, review_phase = evidence_phase(n, stale if stale is not None else 'failed')
        else:
            phase, review_phase = evidence_phase(n, pr_phase(n) or 'approved')
    if APPROVED not in labels and phase not in ('done', 'paused'):
        phase, review_phase = 'unapproved', None
    return phase, review_phase


def evidence_phase(n, phase):
    """Extend a CI-derived phase with the native review state of the head."""
    try:
        review_phase = review_state(n)
    except RateLimitExceeded:
        raise
    except RuntimeError as exc:
        print(f'#{n}: review state unavailable: {exc}')
        review_phase = None
    return apply_review(phase, review_phase)


# #69 follow-up: evidence-based queue categories for the observability
# surfaces. Every open approved issue without an active run falls into
# exactly one category with an actionable blocker. The classification is
# read-only and reuses the same primitives the scheduler trusts (open_pr,
# head_ci_runs, ci_phase, review_state, review.pre_write_failure); it never
# re-derives dispatch policy, changes labels or invents a runnable count.
CATEGORIES = ('manual pause', 'ambiguous write', 'validation retry',
              'exhausted/diagnosis', 'confirmed conflict', 'failed CI',
              'waiting CI', 'ready for human', 'eligible')


def latest_failed_review_run(pn, review_history):
    """The newest completed review run for a PR, if it failed. A newer
    successful run supersedes an older failure, mirroring the scheduler's
    last-attempt view; an active run is not evidence of a failure."""
    latest = None
    for run in review_history or ():
        identity = review_role.worker_identity(run)
        if not identity or identity[0] != pn:
            continue
        if run.get('status') != 'completed':
            continue
        if latest is None or run.get('run_number', 0) > latest.get('run_number', 0):
            latest = run
    if latest is not None and latest.get('conclusion') in {'failure', 'timed_out', 'cancelled'}:
        return latest
    return None


def classify_issue(n, issue, task=None, review_history=(), jobs_of=None):
    """Exactly one evidence-based category plus an actionable blocker (#69).

    Read-only observability contract shared by the Control Center and the
    status surfaces. Order is deliberate: human decisions first, then
    reviewer-run recovery evidence (invisible on the PR itself), then the
    PR/CI/review evidence of the current head.
    """
    issue_labels = {label['name'] for label in issue.get('labels', [])}
    if issue.get('state') != 'open':
        return None
    if PAUSED in issue_labels:
        return 'manual pause', f'{PAUSED} label set by a human; remove it to resume'
    if APPROVED not in issue_labels:
        return None
    if task and task[3]:
        return 'active', f'worker run in progress ({task[0]})'
    pr = open_pr(n)
    if pr is None:
        return ('eligible', 'no permitted open PR yet; exact dispatch eligibility '
                '(dependencies, budgets, runner capacity) lives in the dispatcher')
    pn, sha = pr['number'], pr['head']['sha']
    failed_review = latest_failed_review_run(pn, review_history)
    if failed_review is not None:
        jobs = (jobs_of or worker_jobs)(failed_review['id']) or []
        if review_role.pre_write_failure(jobs):
            return ('validation retry',
                    f'review run {failed_review["id"]} failed before any write; '
                    'bounded automatic retry applies under the existing fences')
        return ('ambiguous write',
                f'review run {failed_review["id"]} has an unverified publication outcome; '
                'no automatic replay — see its MrMap-Review-Reconcile evidence, '
                'maintainer retry required')
    mergeable = gh(f'repos/{REPO}/pulls/{pn}').get('mergeable')
    if mergeable is False:
        return ('confirmed conflict',
                'merge conflicts against the base; the controlled conflict repair '
                'path handles this — it is not pending CI')
    runs = head_ci_runs(pr)
    ci = ci_phase(runs)
    if ci == 'ci failed':
        failing = sorted({str(r.get('name') or r['id']) for r in runs
                          if r['conclusion'] not in ('success', 'neutral', 'skipped')})
        return 'failed CI', 'failing checks: ' + ', '.join(failing[:4])
    if ci == 'awaiting CI':
        reason = 'no CI runs observed for the current head' if not runs else 'required checks still running'
        if mergeable is None:
            reason += '; mergeability still unknown'
        return 'waiting CI', reason
    # The scheduler's own trusted diagnosis contract decides the stalled
    # state; an answered request (plan published for this head) means the
    # single reopened attempt is pending, which is ordinary eligible work.
    pending, plans_here, _ = review_role.diagnosis_state(n, pn, sha)
    if pending and not plans_here:
        return ('exhausted/diagnosis',
                'independent diagnosis requested for this head; a bounded plan '
                'must be published before the next automatic attempt')
    state = review_state(n)
    if state == 'ready for human review':
        return 'ready for human', 'technical pass recorded; human approval still required'
    if state == 'changes requested':
        return 'eligible', 'review correction pending for the current findings'
    return 'eligible', 'green head awaiting its next agent step'


def tracked_numbers(tasks, items):
    # Existing run links keep old tasks discoverable beyond the recent run window.
    numbers = set(tasks) | {n for n, i in items.items() if (i.get('run') or {}).get('text')}
    # Recover orphaned display labels; also include approved/paused open issues
    # without any build run (e.g. adopted PRs awaiting their first review).
    for label in sorted(DISPLAY_LABELS | RUNNER_LABELS | {APPROVED, PAUSED}):
        state = 'open' if label in {APPROVED, PAUSED} else 'all'
        for page in gh(f'repos/{REPO}/issues?state={state}&per_page=100&labels={quote(label)}', paginate=True):
            numbers.update(i['number'] for i in page if 'pull_request' not in i)
    return numbers


def sync():
    tasks = discover_tasks()
    project, items = project_items()
    numbers = tracked_numbers(tasks, items)
    existing = {l['name'] for page in gh(f'repos/{REPO}/labels?per_page=100', paginate=True) for l in page}
    for label in sorted((DISPLAY_LABELS | RUNNER_LABELS) - existing):
        print('Ensure label:', label)
        if not DRY:
            gh(f'repos/{REPO}/labels', '-f', 'name=' + label, '-f', 'color=' + ('5319E7' if label.startswith('runner:') else '1D76DB'))
    for n in sorted(numbers):
        issue = gh(f'repos/{REPO}/issues/{n}')
        if 'pull_request' in issue:
            continue
        labels = {l['name'] for l in issue['labels']}
        item = items.get(n)
        old_link = ((item or {}).get('run') or {}).get('text')
        task = tasks.get(n)
        phase, runner, link, active, at = task or ('approved', '', old_link, False, '')
        phase, review_phase = resolve_phase(n, task, issue['state'], labels)
        if issue['state'] == 'closed' or PAUSED in labels or not active:
            runner = ''
        if APPROVED not in labels and phase not in ('done', 'paused'):
            # Remove our transient metadata, but never override a human's board state.
            phase, runner = 'unapproved', ''
            review_phase = None
        desired = set()
        if 'agent: ' + phase in DISPLAY_LABELS:
            desired.add('agent: ' + phase)
        if review_phase:
            desired.add('agent: ' + review_phase)
        if runner:
            if re.fullmatch(r'mrmap-runner-0[1-5]', runner):
                desired.add('runner: ' + runner[-2:])
        print(f'#{n}: {phase}, runner={runner or "-"}')
        for label in sorted((labels & (DISPLAY_LABELS | RUNNER_LABELS)) - desired):
            if not DRY:
                gh(f'repos/{REPO}/issues/{n}/labels/{quote(label, safe="")}', '-X', 'DELETE')
        for label in sorted(desired - labels):
            if not DRY:
                gh(f'repos/{REPO}/issues/{n}/labels', '-f', 'labels[]=' + label)
        if not item:
            print('  Not in project; existing auto-add workflow must add it.')
            continue
        mutate_field(project, item['id'], 'Agent Runner', runner or None, (item.get('runner') or {}).get('text'))
        mutate_field(project, item['id'], 'Agent Run', link or old_link, old_link)
        if phase == 'unapproved':
            mutate_field(project, item['id'], 'Agent Status', 'e40e87b5', (item.get('agent') or {}).get('optionId'))
            continue
        for name, key, value in zip(('Status', 'Development Phase', 'Agent Status'),
                                    ('status', 'development', 'agent'), OPTIONS[phase]):
            mutate_field(project, item['id'], name, value, (item.get(key) or {}).get('optionId'))


if __name__ == '__main__':
    sync()
