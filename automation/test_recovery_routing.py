"""Guard the status functions required when alternative jobs are skipped."""
from pathlib import Path
import unittest
import re

TASK = Path(__file__).resolve().parents[1] / '.github/workflows/task.yml'


class RecoveryRouting(unittest.TestCase):
    def block(self, name):
        return re.search(r'^  ' + name + r':\n(.*?)(?=^  [a-z_]+:|\Z)',
                         TASK.read_text(), re.M | re.S).group(1)

    def test_downstream_jobs_override_github_implicit_success(self):
        # Exactly one of work/recovery is skipped for every admitted task.
        # A normal `if` still has implicit success() and can be skipped through
        # that ancestor; status functions make the intended result explicit.
        for name in ('refresh', 'preflight', 'repair', 'recheck', 'publish', 'preflight_failed'):
            block = self.block(name)
            condition = re.search(r'    if: (.*?)(?=\n    [a-z-]+:)', block, re.S).group(1)
            self.assertIn('always()', condition, name)
            self.assertIn('!cancelled()', condition, name)

    def test_recovery_failure_cannot_report_success_or_publish_a_patch(self):
        failure = self.block('preflight_failed')
        self.assertIn("inputs.recovery_run != '' && needs.refresh.result == 'success'", failure)
        self.assertIn('exit 1', failure)
        publication = self.block('publish')
        self.assertIn("inputs.recovery_run != ''", publication)
        self.assertIn("'preflight_failed'", publication)
