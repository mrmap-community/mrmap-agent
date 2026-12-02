import unittest
from status import phase_of, task_groups, ci_phase, OPTIONS
from agent import DISPLAY_LABELS, issue_revision


class StatusTests(unittest.TestCase):
    def test_running_runner(self):
        self.assertEqual(phase_of({'work': {'status': 'in_progress', 'runner_name': 'mrmap-runner-04'}}), ('working', 'mrmap-runner-04'))

    def test_hosted_not_runner(self):
        self.assertEqual(phase_of({'preflight': {'status': 'in_progress', 'runner_name': 'GitHub Actions 1'}}), ('validating', ''))

    def test_repair(self):
        self.assertEqual(phase_of({'repair': {'status': 'in_progress', 'runner_name': 'mrmap-runner-02'}}), ('repairing', 'mrmap-runner-02'))

    def test_skipped(self):
        self.assertEqual(phase_of({'work': {'conclusion': 'skipped'}}), (None, ''))

    def test_matrix(self):
        self.assertEqual(set(task_groups({}, [{'name': 'task (1910) / work'}, {'name': 'task (1911) / work'}])), {1910, 1911})

    def test_direct(self):
        self.assertEqual(set(task_groups({'display_title': 'Process issue #1910'}, [{'name': 'work'}])), {1910})

    def test_cancelled(self):
        self.assertEqual(phase_of({'work': {'conclusion': 'cancelled'}}), ('cancelled', ''))

    def test_ci_failure_distinct_from_agent_failure(self):
        self.assertEqual(ci_phase([{'status': 'completed', 'conclusion': 'failure'}]), 'ci failed')
        self.assertNotEqual(OPTIONS['ci failed'], OPTIONS['failed'])
        self.assertEqual(OPTIONS['ci failed'], ('ec548c39', '7438f164', '56069303'))

    def test_wait_for_remaining_ci(self):
        self.assertEqual(ci_phase([{'status': 'completed', 'conclusion': 'failure'},
                                   {'status': 'in_progress', 'conclusion': None}]), 'awaiting CI')

    def test_ci_success(self):
        self.assertEqual(ci_phase([{'status': 'completed', 'conclusion': 'success'}]), 'review')

    def test_ci_cancelled_not_completed_successfully(self):
        self.assertEqual(ci_phase([{'status': 'completed', 'conclusion': 'cancelled'}]), 'ci failed')

    def test_ci_label_does_not_invalidate_task(self):
        issue = {'title': 'Bug', 'state': 'open', 'labels': [{'name': 'agent: approved'}]}
        before = issue_revision(issue)
        issue['labels'].append({'name': 'agent: ci failed'})
        self.assertIn('agent: ci failed', DISPLAY_LABELS)
        self.assertEqual(issue_revision(issue), before)
