import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
DOC = 'docs/source/guide.rst'
TITLE = 'Intro\n\nRelated\n=======\n\nDetails\n'


class HeadingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.git('init', '-q')
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.org',
                 'commit', '-qm', 'base', '--allow-empty')

    def git(self, *args, check=True):
        return subprocess.run(['git', *args], cwd=self.root, check=check, capture_output=True)

    def fix(self):
        subprocess.run(['python3', '-I', ROOT / 'automation/rst_headings.py'],
                       cwd=self.root, check=True)

    def test_exact_repair_before_freeze(self):
        path = self.root / DOC
        path.parent.mkdir(parents=True)
        path.write_text(TITLE)
        self.git('add', '.')
        self.assertNotEqual(self.git('diff', '--cached', '--check', check=False).returncode, 0)
        self.fix()
        self.fix()
        self.assertEqual(path.read_text(), TITLE.replace('=======', '========'))
        self.git('diff', '--cached', '--check')
        self.git('diff', '--exit-code')

    def test_conflicts_existing_files_links_and_literals_stay_blocked(self):
        path = self.root / DOC
        path.parent.mkdir(parents=True)
        path.write_text('Intro\n')
        self.git('add', '.')
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.org',
                 'commit', '-qm', 'existing')
        path.write_text(TITLE)
        (path.parent / 'conflict.rst').write_text('<<<<<<< ours\n' + TITLE + '>>>>>>> theirs\n')
        (path.parent / 'literal.rst').write_text('Example::\n\n    Related\n    =======\n')
        (path.parent / 'link.rst').symlink_to('guide.rst')
        (self.root / 'other.rst').write_text(TITLE)
        self.git('add', '.')
        before = self.git('write-tree').stdout
        self.fix()
        self.assertEqual(before, self.git('write-tree').stdout)
        self.git('diff', '--exit-code')
        self.assertNotEqual(self.git('diff', '--cached', '--check', check=False).returncode, 0)

    def test_both_checks_use_trusted_code_before_validation(self):
        jobs = yaml.safe_load((ROOT / '.github/workflows/task.yml').read_text())['jobs']
        for name in ('preflight', 'recheck'):
            steps = jobs[name]['steps']
            step = next(s for s in steps if s.get('name') == 'Reconstruct proposed changes')
            self.assertIn('inputs.recovery_autofix', step['env']['RST_AUTOFIX'])
            self.assertIn('== new && "$RST_AUTOFIX" == true', step['run'])
            self.assertIn('python3 -I "$GITHUB_WORKSPACE/controller/automation/rst_headings.py"', step['run'])
            self.assertTrue(any('check whitespace git diff --cached --check HEAD'
                                in s.get('run', '') for s in steps[steps.index(step)+1:]))
