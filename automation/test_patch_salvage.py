"""Exercise the actual work/repair patch finalization steps with real Git trees."""
import json
import os
import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path


WORKFLOW = Path(__file__).resolve().parents[1] / '.github/workflows/task.yml'


class PatchSalvageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git('init', '-q')
        self.git('config', 'user.name', 'test')
        self.git('config', 'user.email', 'test@example.com')
        self.file = self.repo / 'example.txt'
        self.file.write_text('original\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'initial')
        self.sha = self.git('rev-parse', 'HEAD').strip()
        self.patch = self.root / 'output.patch'
        self.input = self.root / 'candidate.patch'
        self.input.write_text('not the same patch\n')
        import yaml
        workflow = yaml.safe_load(WORKFLOW.read_text())
        self.blocks = []
        for job in ('work', 'repair'):
            script = next(step['run'] for step in workflow['jobs'][job]['steps']
                          if 'echo "OpenCode exit code: $status"' in step.get('run', ''))
            body = script.split('echo "OpenCode exit code: $status"', 1)[1]
            body = body.split(') > "$phase_log"', 1)[0]
            self.blocks.append(textwrap.dedent(body))
        self.assertEqual(len(self.blocks), 2)

    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.repo, text=True)

    def finish(self, stage, status=0, kind='ci', sha=None):
        self.patch.unlink(missing_ok=True)
        return subprocess.run(
            ['bash', '-euo', 'pipefail', '-c', textwrap.dedent(self.blocks[stage])],
            cwd=self.repo, capture_output=True, text=True,
            env={**os.environ, 'status': str(status), 'sha': sha or self.sha,
                 'TASK': json.dumps({'kind': kind}), 'PATCH': str(self.patch),
                 'INPUT_DIR': str(self.root), 'MERGE_HELPER': str(self.root / 'reject.py')})

    def test_only_zero_exit_with_changes_proceeds_in_both_stages(self):
        self.file.write_text('changed\n')
        for stage in (0, 1):
            for status in (0, 1, 124):
                with self.subTest(stage=stage, status=status):
                    result = self.finish(stage, status)
                    if status == 0:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertIn('+changed', self.patch.read_text())
                    else:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertFalse(self.patch.exists())

    def test_empty_patch_still_fails(self):
        for stage in (0, 1):
            with self.subTest(stage=stage):
                self.assertNotEqual(self.finish(stage).returncode, 0)
                self.assertEqual(self.patch.read_bytes(), b'')

    def test_changed_head_is_not_salvaged(self):
        self.file.write_text('changed\n')
        for stage in (0, 1):
            with self.subTest(stage=stage):
                self.assertNotEqual(self.finish(stage, sha='f' * 40).returncode, 0)
                self.assertFalse(self.patch.exists())

    def test_identical_repair_is_not_rechecked(self):
        self.file.write_text('changed\n')
        self.git('add', '.')
        self.input.write_text(self.git('diff', '--cached', '--binary', '--full-index', self.sha))
        self.assertNotEqual(self.finish(1).returncode, 0)

    def test_failed_conflict_validation_is_not_salvaged(self):
        self.file.write_text('changed\n')
        (self.root / 'reject.py').write_text('raise SystemExit(1)\n')
        for stage in (0, 1):
            with self.subTest(stage=stage):
                self.assertNotEqual(self.finish(stage, kind='conflict').returncode, 0)
                self.assertFalse(self.patch.exists())
