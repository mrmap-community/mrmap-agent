import unittest
from status import phase_of, task_groups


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
