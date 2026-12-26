"""Read-only controller snapshot; only the designated dashboard issue is edited."""
import datetime as dt
import json
from urllib.parse import quote

from agent import (APPROVED, REPO, OWNER, is_agent_runner, task_branch,
                   permitted_pr, RateLimitExceeded)
from status import (CONTROLLER, gh, pages, rest_pages, task_groups, phase_of,
                    classify_issue, CATEGORIES)
from review import worker_identity as review_identity, META, MARKER as REVIEW_MARKER, review_bot

DASHBOARD = 10
MARKER = '<!-- mrmap-agent-dashboard -->'

PENDING = {'queued', 'waiting', 'pending', 'requested'}
ATTENTION = {'agent: failed', 'agent: ci failed', 'agent: paused'}
BASE = 'https://github.com/'


def cell(value):
    """Render external issue/job strings as text, never Markdown or mentions."""
    value = ' '.join(str(value or '').split())[:180]
    return ''.join(f'&#{ord(c)};' if c in '\\|[]()*_' + chr(96) + '@!#~<>&' else c
                   for c in value)


def issue_link(number, issues):
    return f'[{REPO}#{number}]({BASE}{REPO}/issues/{number}) {cell(issues.get(number, {}).get("title", ""))}'


def job_link(run, job):
    return f'[Live log]({BASE}{CONTROLLER}/actions/runs/{int(run["id"])}/job/{int(job["id"])})'


def elapsed(start, now):
    if not start:
        return '—'
    try:
        seconds = max(0, int((now - dt.datetime.fromisoformat(start.replace('Z', '+00:00'))).total_seconds()))
    except (TypeError, ValueError):
        return '—'
    minutes = seconds // 60
    return f'{minutes // 60}h {minutes % 60:02d}m' if minutes >= 60 else f'{minutes}m'


def collect_runs():
    runs = {}
    for status in sorted(PENDING | {'in_progress'}):
        for run in pages(f'repos/{CONTROLLER}/actions/runs?status={status}&per_page=100',
                         'workflow_runs', controller=True):
            runs[run['id']] = run
    return [(run, pages(f'repos/{CONTROLLER}/actions/runs/{run["id"]}/jobs?per_page=100',
                        'jobs', controller=True))
            for run in sorted(runs.values(), key=lambda item: item['id'])
            if run['status'] != 'completed']


def collect_issues(numbers):
    issues = {}
    for label in sorted({APPROVED} | ATTENTION):
        for page in gh(f'repos/{REPO}/issues?state=open&labels={quote(label)}&per_page=100', paginate=True):
            for issue in page:
                if 'pull_request' not in issue:
                    issues[issue['number']] = issue
    for number in sorted(numbers - issues.keys()):
        issues[number] = gh(f'repos/{REPO}/issues/{number}')
    return issues


def snapshot(runs):
    assignments, tasks = {}, {}
    for run, jobs in runs:
        groups = task_groups(run, jobs)
        by_job = {job['id']: number for number, group in groups.items()
                  for job in group.values()}
        for number, group in groups.items():
            phase, _ = phase_of(group)
            if phase:
                tasks.setdefault(number, []).append((phase, run))
        for job in jobs:
            name = job.get('runner_name') or ''
            if job.get('status') == 'in_progress' and is_agent_runner(name):
                assignments.setdefault(name, []).append((run, job, by_job.get(job['id'])))
    return assignments, tasks


def labels(issue):
    return {label['name'] for label in issue.get('labels', [])}


def review_rows(runs):
    """Active review workflow runs: (pr, issue, phase, runner, run, jobs by name)."""
    rows = []
    for run, jobs in runs:
        identity = review_identity(run)
        if not identity:
            continue
        pr, _, number, _ = identity
        by_name = {job['name']: job for job in jobs}
        phase, runner = phase_of(by_name)
        rows.append((pr, number, phase or 'queued', runner, run, by_name))
    return rows


def review_board(numbers):
    """Per-PR technical review state from the reviewer identity's formal reviews."""
    rows = []
    for number in sorted(numbers):
        try:
            rows.extend(_review_rows_for(number))
        except RateLimitExceeded:
            raise
        except Exception as exc:  # A review lookup must never break the dashboard refresh.
            print(f'Review board skipped issue {number}: {exc}', flush=True)
    return rows


def _review_rows_for(number):
    branch = task_branch(number)
    prs = gh(f'repos/{REPO}/pulls?state=open&head={quote(OWNER + ":" + branch)}')
    if len(prs) != 1 or not permitted_pr(number, prs[0], prs[0]['base']['ref']):
        return []
    pr = prs[0]
    reviews = rest_pages(f'repos/{REPO}/pulls/{pr["number"]}/reviews?per_page=100')
    mine = [r for r in reviews if (r.get('user') or {}).get('login', '').lower() == review_bot()
            and REVIEW_MARKER.search(r.get('body') or '')]
    author = (pr.get('user') or {}).get('login', '').lower()
    humans = [r for r in reviews if r['state'] == 'APPROVED'
              and (r.get('user') or {}).get('login', '').lower() not in {review_bot(), author}]
    if not mine and not humans:
        return []
    last = max(mine, key=lambda r: (r.get('submitted_at') or '', r['id']), default=None)
    meta = {}
    if last:
        match = META.search(last['body'])
        if match:
            try:
                meta = json.loads(match.group(1))
            except ValueError:
                meta = {}
    findings = (' · '.join(f'{p}: {meta.get(p.lower(), 0)}' for p in ('P0', 'P1', 'P2', 'P3'))
                if meta else '—')
    return [{'issue': number, 'pr': pr['number'], 'state': last['state'] if last else '—',
             'sha': meta.get('sha') or '', 'model': meta.get('model') or '—',
             'cycles': meta.get('cycles', 0), 'findings': findings,
             'link': last['html_url'] if last else '',
             'human': 'yes' if humans else 'open'}]


def render(runs, issues, now, categories=None):
    categories = categories or {}
    assignments, tasks = snapshot(runs)
    count = len(assignments)
    lines = [
        MARKER, '## Runner dashboard', '',
        f'**Last successful refresh:** {now:%Y-%m-%d %H:%M:%S} UTC',
        '', f'**{count} runners with active controller jobs**', '',
        'Capacity and idle/online status are unknown without runner administration access. See Runner availability below.',
        '', '| Runner | Assignment | Issue / task | Current step | Runtime | Job |',
        '| --- | --- | --- | --- | --- | --- |',
    ]
    if not assignments:
        lines.append('| — | No active runner assignment found | — | — | — | — |')
    for runner, entries in sorted(assignments.items()):
        for run, job, number in entries:
            step = next((s.get('name') for s in job.get('steps', [])
                         if s.get('status') == 'in_progress'), None)
            task = issue_link(number, issues) if number is not None else 'Other controller job'
            lines.append(f'| {runner} | 🟢 Working | {task} | {cell(step or job["name"])} | '
                         f'{elapsed(job.get("started_at"), now)} | {job_link(run, job)} |')
    active_numbers = {number for entries in assignments.values()
                      for _, _, number in entries if number is not None}
    other = [(n, phase, run) for n, entries in sorted(tasks.items())
             if n not in active_numbers for phase, run in entries
             if phase in {'queued', 'working', 'validating', 'repairing'}]
    lines += ['', f'### Other active tasks ({len(other)})', '',
              'Includes queued and GitHub-hosted preparation/validation jobs.']
    for number, phase, run in other[:30]:
        lines.append(f'- {issue_link(number, issues)} — {phase} '
                     f'([run]({BASE}{CONTROLLER}/actions/runs/{int(run["id"])}))')
    if not other:
        lines.append('- None')
    elif len(other) > 30:
        lines.append(f'- … {len(other) - 30} more')
    # #69 follow-up: one evidence-based category per approved open issue
    # without an active run, instead of one lumped "approved without a run"
    # list that mixed human-ready work with failures and pauses.
    waiting = [n for n, issue in sorted(issues.items())
               if issue.get('state') == 'open' and APPROVED in labels(issue)
               and n not in tasks]
    lines += ['', f'### Queue by evidence ({len(waiting)})', '',
              'Read-only classification over the exact head, run chronology and native '
              'review evidence. Not a guaranteed runnable queue: exact dispatch eligibility '
              '(dependencies, budgets, runner capacity) lives in the dispatcher and is not '
              'reported here.', '']
    if not waiting:
        lines.append('- None')
    else:
        for category in CATEGORIES:
            members = [n for n in waiting if (categories.get(n) or ('',))[0] == category]
            detail = '; '.join(f'{REPO}#{n} — {cell((categories[n] or ("", ""))[1])}'
                               for n in members[:8]) or '—'
            if len(members) > 8:
                detail += f' · … {len(members) - 8} more'
            lines.append(f'- **{category}** ({len(members)}): {detail}')
        unknown = [n for n in waiting if not categories.get(n)]
        if unknown:
            lines.append('- **unclassified** (' + str(len(unknown)) + '): evidence unavailable for '
                         + ', '.join(f'{REPO}#{n}' for n in unknown[:8])
                         + (f' · … {len(unknown) - 8} more' if len(unknown) > 8 else ''))
    attention = [(n, sorted(labels(issue) & ATTENTION)) for n, issue in sorted(issues.items())
                 if issue.get('state') == 'open' and labels(issue) & ATTENTION]
    lines += ['', f'### Attention ({len(attention)})', '',
              'Based on existing issue labels; the normal status workflow reconciles these separately.']
    for number, states in attention[:30]:
        lines.append(f'- {issue_link(number, issues)} — {cell(", ".join(states))}')
    if not attention:
        lines.append('- None')
    elif len(attention) > 30:
        lines.append(f'- … {len(attention) - 30} more')
    reviews = review_rows(runs)
    lines += ['', f'### Technical reviews ({len(reviews)})', '',
              'Independent reviewer role; a technical pass never replaces the human approval.']
    for pr, number, phase, runner, run, by_name in reviews[:20]:
        step = next((s.get('name') for job in by_name.values() for s in job.get('steps', [])
                     if s.get('status') == 'in_progress'), None)
        started = next((job.get('started_at') for job in by_name.values() if job.get('started_at')), None)
        lines.append(f'- {issue_link(number, issues)} → [PR #{pr}]({BASE}{REPO}/pull/{pr}) — {phase}'
                     f'{" on " + runner if runner else ""} · {cell(step or "waiting")} · '
                     f'{elapsed(started, now)} · [job]({BASE}{CONTROLLER}/actions/runs/{int(run["id"])})')
    if not reviews:
        lines.append('- None')
    board = review_board(set(issues))
    lines += ['', f'### Technical review board ({len(board)})', '',
              'Last formal review per PR. Human approval counts only non-bot, non-author approvals.', '',
              '| Issue | PR | Last review | Reviewed commit | Model | Cycles | Findings | Human approval |',
              '| --- | --- | --- | --- | --- | --- | --- | --- |']
    if not board:
        lines.append('| — | — | No formal review yet | — | — | — | — | open |')
    for row in board[:30]:
        review_link = f'[review]({row["link"]})' if row['link'] else '—'
        lines.append(f'| {issue_link(row["issue"], issues)} | [#{row["pr"]}]({BASE}{REPO}/pull/{row["pr"]}) '
                     f'| {cell(row["state"])} {review_link} | `{row["sha"][:12] or "—"}` | {cell(row["model"])} '
                     f'| {row["cycles"]} | {cell(row["findings"])} | {row["human"]} |')
    lines += ['', '### Links', '',
              f'[Runner availability]({BASE}{CONTROLLER}/settings/actions/runners) · '
              f'[All workflow runs]({BASE}{CONTROLLER}/actions) · '
              '[MrMap project](https://github.com/orgs/mrmap-community/projects/3) · '
              f'[Refresh manually]({BASE}{CONTROLLER}/actions/workflows/dashboard.yml)',
              '', 'Automatically refreshed every 15 minutes (best effort), or manually. '
              'Reload this issue to see the latest snapshot. If refresh fails, the previous timestamp remains visible.']
    return '\n'.join(lines) + '\n'


def main():
    runs = collect_runs()
    _, tasks = snapshot(runs)
    issues = collect_issues(set(tasks))
    # One read-only history read feeds the reviewer-run recovery categories.
    history = pages(f'repos/{CONTROLLER}/actions/workflows/review-work.yml/runs?per_page=100',
                    'workflow_runs', controller=True)
    categories = {}
    for number, issue in issues.items():
        if issue.get('state') != 'open' or APPROVED not in labels(issue) or number in tasks:
            continue
        try:
            categories[number] = classify_issue(number, issue, review_history=history)
        except RateLimitExceeded:
            raise
        except Exception as exc:  # one unavailable lookup never breaks the snapshot
            print(f'Queue classification skipped issue {number}: {exc}', flush=True)
    body = render(runs, issues, dt.datetime.now(dt.timezone.utc), categories)
    path = f'repos/{CONTROLLER}/issues/{DASHBOARD}'
    issue = gh(path, controller=True)
    if issue.get('state') != 'open' or MARKER not in (issue.get('body') or '') or 'pull_request' in issue:
        raise RuntimeError('Dashboard target is not the expected open dashboard issue')
    gh(path, '-X', 'PATCH', '-f', 'body=' + body, controller=True)
    print(f'Updated {CONTROLLER}#{DASHBOARD}')


if __name__ == '__main__':
    main()
