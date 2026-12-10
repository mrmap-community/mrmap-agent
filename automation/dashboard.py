"""Read-only controller snapshot; only the designated dashboard issue is edited."""
import datetime as dt
import html
from urllib.parse import quote

from agent import APPROVED, PAUSED, REPO, RUNNER_LABELS
from status import CONTROLLER, gh, pages, task_groups, phase_of

DASHBOARD = 10
MARKER = '<!-- mrmap-agent-dashboard -->'
RUNNERS = sorted('mrmap-runner-' + label.rsplit(' ', 1)[1] for label in RUNNER_LABELS)
PENDING = {'queued', 'waiting', 'pending', 'requested'}
ATTENTION = {'agent: failed', 'agent: ci failed', 'agent: paused'}
BASE = 'https://github.com/'


def cell(value):
    """Render external issue/job strings as text, never Markdown or mentions."""
    value = ' '.join(str(value or '').split())[:180]
    value = html.escape(value, quote=True)
    return ''.join(f'&#{ord(c)};' if c in '\\|[]()*_' + chr(96) + '@!#~' else c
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
            if job.get('status') == 'in_progress' and name in RUNNERS:
                assignments.setdefault(name, []).append((run, job, by_job.get(job['id'])))
    return assignments, tasks


def labels(issue):
    return {label['name'] for label in issue.get('labels', [])}


def render(runs, issues, now):
    assignments, tasks = snapshot(runs)
    count = len(assignments)
    lines = [
        MARKER, '## Runner dashboard', '',
        f'**Last successful refresh:** {now:%Y-%m-%d %H:%M:%S} UTC',
        '', f'**{count} / {len(RUNNERS)} runners assigned** · '
        + '█' * count + '░' * (len(RUNNERS) - count), '',
        'Unassigned means no active controller job was found; it does not prove that the runner is online or free.',
        '', '| Runner | Assignment | Issue / task | Current step | Runtime | Job |',
        '| --- | --- | --- | --- | --- | --- |',
    ]
    for runner in RUNNERS:
        entries = assignments.get(runner, [])
        if not entries:
            lines.append(f'| {runner} | ⚪ Unassigned / unknown | — | — | — | — |')
            continue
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
    waiting = [n for n, issue in sorted(issues.items())
               if issue.get('state') == 'open' and APPROVED in labels(issue)
               and not (labels(issue) & (ATTENTION | {'agent: awaiting CI'}))
               and n not in tasks]
    lines += ['', f'### Approved without a visible active run ({len(waiting)})', '',
              'Not a guaranteed runnable queue: dependencies, existing PRs and retry gates may prevent dispatch.']
    for number in waiting[:30]:
        lines.append(f'- {issue_link(number, issues)}')
    if not waiting:
        lines.append('- None')
    elif len(waiting) > 30:
        lines.append(f'- … {len(waiting) - 30} more')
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
    lines += ['', '### Links', '',
              f'[Runner availability]({BASE}{CONTROLLER}/settings/actions/runners) · '
              f'[All workflow runs]({BASE}{CONTROLLER}/actions) · '
              '[MrMap project](https://github.com/orgs/mrmap-community/projects/3) · '
              f'[Refresh manually]({BASE}{CONTROLLER}/actions/workflows/dashboard.yml)',
              '', 'Automatically refreshed on agent workflow events and every 15 minutes (best effort). '
              'Reload this issue to see the latest snapshot. If refresh fails, the previous timestamp remains visible.']
    return '\n'.join(lines) + '\n'


def main():
    runs = collect_runs()
    _, tasks = snapshot(runs)
    issues = collect_issues(set(tasks))
    body = render(runs, issues, dt.datetime.now(dt.timezone.utc))
    path = f'repos/{CONTROLLER}/issues/{DASHBOARD}'
    issue = gh(path, controller=True)
    if issue.get('state') != 'open' or MARKER not in (issue.get('body') or '') or 'pull_request' in issue:
        raise RuntimeError('Dashboard target is not the expected open dashboard issue')
    gh(path, '-X', 'PATCH', '-f', 'body=' + body, controller=True)
    print(f'Updated {CONTROLLER}#{DASHBOARD}')


if __name__ == '__main__':
    main()
