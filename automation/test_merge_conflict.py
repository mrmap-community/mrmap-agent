import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import merge_conflict as m


class NativeMergeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / 'repo'
        self.repo.mkdir()
        self.git('init', '-q')
        self.git('config', 'user.name', 'test')
        self.git('config', 'user.email', 'test@example.com')
        self.file = self.repo / 'conflict.txt'
        self.file.write_text('original\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'initial')
        self.git('branch', 'base')
        self.file.write_text('from PR\n')
        self.git('commit', '-qam', 'PR')
        head = self.git('rev-parse', 'HEAD')
        self.git('checkout', '-q', 'base')
        self.file.write_text('from base\n')
        (self.repo / 'clean.txt').write_text('base change\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'base')
        self.task = {'sha': head, 'base_sha': self.git('rev-parse', 'HEAD')}

    def test_cli_deterministic_conflict_exits_42(self):
        # A candidate-inherent unresolvable conflict must be distinguishable
        # from platform death: exit 42 plus one masked-safe error line.
        env = dict(os.environ, TASK=json.dumps({'sha': 'x', 'base_sha': 'y'}))
        proc = subprocess.run([sys.executable, str(Path(m.__file__)), 'validate', str(self.repo)],
                              env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, m.DETERMINISTIC_CONFLICT)
        self.assertIn('error: deterministic merge conflict', proc.stderr)

    def test_cli_usage_error_is_not_a_deterministic_conflict(self):
        env = dict(os.environ, TASK='{}')
        proc = subprocess.run([sys.executable, str(Path(m.__file__)), 'bogus', str(self.repo)],
                              env=env, capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, m.DETERMINISTIC_CONFLICT)
        self.assertNotEqual(proc.returncode, 0)

    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.repo).decode().strip()

    def baseline(self):
        tree, paths = m.merge_tree(self.repo, self.task)
        self.assertEqual(paths, {'conflict.txt': '100644'})
        temporary = self.git('commit-tree', tree, '-p', self.task['sha'],
                             '-p', self.task['base_sha'], '-m', 'baseline')
        self.git('checkout', '-q', '--detach', temporary)
        self.assertEqual((self.repo / 'clean.txt').read_text(), 'base change\n')
        return tree

    def resolve(self):
        self.file.write_text('from PR and base\n')
        self.git('add', 'conflict.txt')

    def test_resolved_tree_can_form_real_two_parent_commit(self):
        self.baseline()
        self.resolve()
        tree = m.validate(self.repo, self.task)
        final = self.git('commit-tree', tree, '-p', self.task['sha'],
                         '-p', self.task['base_sha'], '-m', 'resolution')
        self.assertEqual(self.git('show', '-s', '--format=%P', final),
                         self.task['sha'] + ' ' + self.task['base_sha'])
        self.assertEqual(self.git('show', final + ':clean.txt'), 'base change')
        self.assertEqual(self.git('show', final + ':conflict.txt'), 'from PR and base')

    def test_unresolved_markers_rejected(self):
        self.baseline()
        self.file.write_text(self.file.read_text() + 'partial\n')
        self.git('add', 'conflict.txt')
        with self.assertRaisesRegex(ValueError, 'Unresolved'):
            m.validate(self.repo, self.task)

    def test_lone_separator_rejected(self):
        self.baseline()
        self.file.write_text('from PR\n=======\nfrom base\n')
        self.git('add', 'conflict.txt')
        with self.assertRaisesRegex(ValueError, 'separator'):
            m.validate(self.repo, self.task)

    def test_patch_roundtrip_reconstructs_identical_tree(self):
        self.baseline()
        self.resolve()
        expected = m.validate(self.repo, self.task)
        proposed = subprocess.check_output(
            ['git', 'diff', '--cached', '--binary', '--full-index', 'HEAD'], cwd=self.repo)
        target = Path(self.temp.name) / 'reconstructed'
        native_git = m.git

        def local_origin(repo, *args, **kwargs):
            if args[:3] == ('remote', 'add', 'origin'):
                args = (*args[:3], str(self.repo))
            return native_git(repo, *args, **kwargs)

        with patch.object(m, 'git', side_effect=local_origin):
            self.assertEqual(m.checkout(target, self.task), ['conflict.txt'])
            subprocess.run(['git', 'apply', '--index', '--binary'], cwd=target,
                           input=proposed, check=True)
            self.assertEqual(m.validate(target, self.task), expected)

    def test_unrelated_change_rejected(self):
        self.baseline()
        self.resolve()
        (self.repo / 'clean.txt').write_text('unrelated\n')
        self.git('add', '.')
        with self.assertRaisesRegex(ValueError, 'all and only'):
            m.validate(self.repo, self.task)

    def test_protected_conflict_rejected(self):
        with patch.object(m, 'protected', return_value=True):
            with self.assertRaisesRegex(ValueError, 'Protected'):
                m.merge_tree(self.repo, self.task)

    def test_clean_merge_is_not_a_conflict_task(self):
        with self.assertRaisesRegex(ValueError, 'Expected native'):
            m.merge_tree(self.repo, {'sha': self.task['sha'], 'base_sha': self.task['sha']})

    def test_resolution_cannot_delete_conflicting_file(self):
        self.baseline()
        self.git('rm', '-q', 'conflict.txt')
        with self.assertRaises((ValueError, subprocess.CalledProcessError)):
            m.validate(self.repo, self.task)
