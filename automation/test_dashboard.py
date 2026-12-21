import datetime as dt
import unittest
from unittest.mock import patch

from dashboard import MARKER, cell, elapsed, main, render, snapshot
from status import current_job_link

NOW = dt.datetime(2026, 12, 10, 7, 40, tzinfo=dt.timezone.utc)
RUN = {'id': 42, 'display_title': 'MrMap Agent', 'html_url': 'https://github.com/run'}
WORK = {'id': 43, 'name': 'task (1694) / work', 'status': 'in_progress',
        'runner_name': 'mrmap-runner-01', 'started_at': '2026-12-10T07:33:48Z',
        'html_url': 'https://github.com/job',
        'steps': [{'name': 'Run OpenCode', 'status': 'in_progress'}]}
REPAIR = {'id': 44, 'name': 'task (1746) / repair', 'status': 'in_progress',
          'runner_name': 'mrmap-runner-02'}
HOSTED = {'id': 45, 'name': 'task (670) / preflight', 'status': 'in_progress',
          'runner_name': 'GitHub Actions 1'}
QUEUED = {'id': 46, 'name': 'task (1281) / work', 'status': 'queued'}
DONE = {'id': 47, 'name': 'task (1821) / work', 'status': 'completed',
        'runner_name': 'mrmap-runner-03', 'conclusion': 'success'}


def issue(title, *labels):
    return {'title': title, 'state': 'open', 'labels': [{'name': label} for label in labels]}


class DashboardTests(unittest.TestCase):
    def test_actual_runner_and_steps(self):
        runs = [(RUN, [WORK, REPAIR, HOSTED, QUEUED, DONE])]
        issues = {1694: issue('Systemtest', 'agent: approved'),
                  1746: issue('Recovery'), 670: issue('Metadata'), 1281: issue('Map context'),
                  1821: issue('Dashboard'), 111: issue('Waiting', 'agent: approved'),
                  112: issue('Broken', 'agent: ci failed'), 113: issue('Paused', 'agent: paused', 'agent: approved')}
        assignments, tasks = snapshot(runs)
        self.assertEqual(set(assignments), {'mrmap-runner-01', 'mrmap-runner-02'})
        self.assertIn(1281, tasks)
        body = render(runs, issues, NOW, {111: ('eligible', 'no permitted open PR yet'),
                                          113: ('manual pause', 'agent: paused label set by a human')})
        self.assertTrue(body.startswith(MARKER))
        self.assertIn('2 runners with active controller jobs', body)
        self.assertIn('Systemtest', body)
        self.assertIn('Run OpenCode', body)
        self.assertIn('6m', body)
        self.assertIn('/actions/runs/42/job/43', body)
        self.assertNotIn('mrmap-runner-03 |', body)
        self.assertIn('Queue by evidence (2)', body)
        self.assertIn('**eligible** (1)', body)
        self.assertIn('**manual pause** (1)', body)
        self.assertIn('Attention (2)', body)
        self.assertIn('validating', body)
        self.assertIn('queued', body)

    def test_docker_runner(self):
        docker = dict(WORK, runner_name='mrmap-runner-docker-0123456789ab')
        assignments, _ = snapshot([(RUN, [docker, HOSTED])])
        self.assertEqual(set(assignments), {'mrmap-runner-docker-0123456789ab'})
        self.assertIn('mrmap-runner-docker-0123456789ab', render([(RUN, [docker])], {}, NOW))

    def test_direct_and_other_jobs(self):
        direct = {'id': 50, 'display_title': 'Process issue #9'}
        work = dict(WORK, name='work')
        other = dict(REPAIR, name='smoke')
        assignments, _ = snapshot([(direct, [work]), (RUN, [other])])
        self.assertEqual(assignments['mrmap-runner-01'][0][2], 9)
        self.assertIsNone(assignments['mrmap-runner-02'][0][2])

    def test_empty_snapshot_does_not_claim_idle(self):
        body = render([], {}, NOW)
        self.assertIn('0 runners with active controller jobs', body)
        self.assertIn('Capacity and idle/online status are unknown', body)

    def test_untrusted_text(self):
        escaped = cell('@someone | [x](bad) <script> & #1\nnext')
        for raw in ('@someone', '|', '[x]', '<script>', '\n'):
            self.assertNotIn(raw, escaped)

    def test_elapsed(self):
        self.assertEqual(elapsed(None, NOW), '—')
        self.assertEqual(elapsed('invalid', NOW), '—')
        self.assertEqual(elapsed('2026-12-10T06:00:00Z', NOW), '1h 40m')

    def test_target_guard(self):
        with patch('dashboard.collect_runs', return_value=[]), patch('dashboard.collect_issues', return_value={}), \
                patch('dashboard.pages', return_value=[]), \
                patch('dashboard.gh', return_value={'state': 'open', 'body': 'unrelated'}) as gh:
            with self.assertRaises(RuntimeError):
                main()
            self.assertEqual(gh.call_count, 1)

    def test_refresh_only_target(self):
        with patch('dashboard.collect_runs', return_value=[]), patch('dashboard.collect_issues', return_value={}), \
                patch('dashboard.pages', return_value=[]), \
                patch('dashboard.gh', return_value={'state': 'open', 'body': MARKER}) as gh:
            main()
            self.assertEqual(gh.call_count, 2)
            args = gh.call_args.args
            self.assertEqual(args[:3], ('repos/mrmap-community/mrmap-agent/issues/10', '-X', 'PATCH'))
            self.assertTrue(gh.call_args.kwargs['controller'])

    def test_current_job_link(self):
        self.assertEqual(current_job_link(RUN, {'work': WORK}), WORK['html_url'])
        self.assertEqual(current_job_link(RUN, {'work': DONE}), RUN['html_url'])
