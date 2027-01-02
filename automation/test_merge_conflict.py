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

class GettextMergeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / 'repo'
        self.repo.mkdir()
        self.git('init', '-q')
        self.git('config', 'user.name', 'test')
        self.git('config', 'user.email', 'test@example.com')
        self.po, self.mo = self.repo / m.GETTEXT_PO, self.repo / m.GETTEXT_MO
        self.po.parent.mkdir(parents=True)
        self.write_pair('ancestor')
        self.git('add', '.')
        self.git('commit', '-qm', 'ancestor')
        self.git('branch', 'base')
        self.write_pair('head')
        self.git('commit', '-qam', 'head')
        head = self.git('rev-parse', 'HEAD')
        self.git('checkout', '-q', 'base')
        self.write_pair('target')
        self.git('commit', '-qam', 'target')
        self.task = {'sha': head, 'base_sha': self.git('rev-parse', 'HEAD'),
                     'gettext_merge': True}

    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.repo).decode().strip()

    @staticmethod
    def source(value):
        return ('msgid ""\nmsgstr ""\n'
                '"Content-Type: text/plain; charset=UTF-8\\n"\n\n'
                'msgid "test"\nmsgstr "' + value + '"\n').encode()

    @staticmethod
    def fake_compile(source):
        # Distinct bounded binary stage fixtures to test Git policy without
        # pretending to run the real compiler on a host without gettext.
        import hashlib
        import struct
        # Valid little-endian MO with one translation and a stable synthetic
        # value, sufficient for exercising native binary merge behaviour.
        original = b'test'
        translated = hashlib.sha256(source).hexdigest().encode()
        return (struct.pack('<7I', 0x950412de, 0, 1, 28, 36, 0, 0)
                + struct.pack('<4I', len(original), 44, len(translated), 49)
                + original + b'\0' + translated + b'\0')

    def write_pair(self, value):
        self.po.write_bytes(self.source(value))
        self.mo.write_bytes(self.fake_compile(self.po.read_bytes()))

    def baseline(self):
        tree, paths = m.merge_tree(self.repo, self.task)
        self.assertEqual(paths, {m.GETTEXT_PO: '100644', m.GETTEXT_MO: '100644'})
        commit = self.git('commit-tree', tree, '-p', self.task['sha'],
                          '-p', self.task['base_sha'], '-m', 'baseline')
        self.git('checkout', '-q', '--detach', commit)
        self.po.write_bytes(self.source('resolved'))
        self.git('add', m.GETTEXT_PO)

    def test_explicit_opt_in_required(self):
        with self.assertRaisesRegex(ValueError, 'Binary conflict'):
            m.merge_tree(self.repo, {k: v for k, v in self.task.items() if k != 'gettext_merge'})


    def clean_source_conflict(self, *, source_kind='regular', with_text=True):
        # Reconstruct the native #2342 shape: both MO stages conflict, while
        # the canonical PO cleanly merges from the head. Other actual text
        # conflicts remain model-editable; the clean PO must not be.
        ancestor = self.git('merge-base', self.task['sha'], self.task['base_sha'])
        self.git('checkout', '-q', '--detach', ancestor)
        text = self.repo / 'conflict.txt'
        if with_text:
            text.write_text('ancestor\n')
        if source_kind == 'missing':
            self.po.unlink()
        elif source_kind == 'executable':
            self.po.chmod(0o755)
        self.git('add', '.')
        if with_text or source_kind != 'regular':
            self.git('commit', '-qm', 'clean-source ancestor')
        self.git('branch', 'clean-source-base')
        for side in ('head', 'target'):
            if side == 'target':
                self.git('checkout', '-q', 'clean-source-base')
            value = self.source(side)
            self.mo.write_bytes(self.fake_compile(value))
            if side == 'head' and source_kind != 'missing':
                self.po.write_bytes(value)
            if with_text:
                text.write_text(side + '\n')
            self.git('commit', '-qam', side)
            if side == 'head':
                head = self.git('rev-parse', 'HEAD')
        self.task = {'sha': head, 'base_sha': self.git('rev-parse', 'HEAD'),
                     'gettext_merge': True}
        return text

    def clean_source_baseline(self):
        text = self.clean_source_conflict()
        tree, paths = m.merge_tree(self.repo, self.task)
        self.assertEqual(paths, {'conflict.txt': '100644', m.GETTEXT_MO: '100644'})
        commit = self.git('commit-tree', tree, '-p', self.task['sha'],
                          '-p', self.task['base_sha'], '-m', 'baseline')
        self.git('checkout', '-q', '--detach', commit)
        text.write_text('resolved\n')
        self.git('add', 'conflict.txt')

    def test_clean_canonical_source_admitted_but_never_editable(self):
        with patch.object(m, 'compiled_gettext', side_effect=self.fake_compile):
            self.clean_source_baseline()
            source = self.po.read_bytes()
            self.assertEqual(source, self.source('head'))
            expected = m.regenerate(self.repo, self.task)
            self.assertEqual(m.validate(self.repo, self.task), expected)
            self.assertEqual(self.mo.read_bytes(), self.fake_compile(source))
            self.po.write_bytes(self.source('unauthorized edit'))
            self.git('add', m.GETTEXT_PO)
            with self.assertRaisesRegex(ValueError, 'all and only'):
                m.regenerate(self.repo, self.task)

    def test_missing_clean_source_rejected(self):
        self.clean_source_conflict(source_kind='missing')
        with self.assertRaisesRegex(ValueError, 'Missing or non-regular'):
            m.merge_tree(self.repo, self.task)

    def test_nonregular_clean_source_rejected(self):
        self.clean_source_conflict(source_kind='executable')
        with self.assertRaisesRegex(ValueError, 'Missing or non-regular'):
            m.merge_tree(self.repo, self.task)

    def test_uncompilable_clean_source_and_generated_only_route_rejected(self):
        self.clean_source_conflict(with_text=False)
        with patch.object(m, 'compiled_gettext', side_effect=ValueError('Invalid gettext source')):
            with self.assertRaisesRegex(ValueError, 'Invalid gettext source'):
                m.merge_tree(self.repo, self.task)
        with patch.object(m, 'compiled_gettext', side_effect=self.fake_compile):
            with self.assertRaisesRegex(ValueError, 'deterministic-only task'):
                m.merge_tree(self.repo, self.task)

    @unittest.skipUnless(Path('/usr/bin/msgfmt').is_file(), 'installed msgfmt unavailable')
    def test_clean_source_real_compiler_roundtrip(self):
        self.clean_source_baseline()
        expected = m.regenerate(self.repo, self.task)
        self.assertEqual(m.validate(self.repo, self.task), expected)
        self.assertEqual(self.mo.read_bytes(), m.compiled_gettext(self.po.read_bytes()))
        proposed = subprocess.check_output(
            ['git', 'diff', '--cached', '--binary', '--full-index', 'HEAD'], cwd=self.repo)
        target = Path(self.temp.name) / 'clean-source-reconstructed'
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

    def test_invalid_binary_and_unrelated_binary_conflicts_rejected(self):
        # Even the precise path does not admit a malformed MO stage.
        self.mo.write_bytes(b'\xde\x12\x04\x95' + b'\xff' * 40)
        self.git('commit', '-qam', 'invalid catalogue')
        altered = {**self.task, 'base_sha': self.git('rev-parse', 'HEAD')}
        with self.assertRaisesRegex(ValueError, 'Invalid native gettext binary stage'):
            m.merge_tree(self.repo, altered)
        # A separate native binary conflict with the same extension is not allowed.
        ancestor = self.git('merge-base', self.task['sha'], self.task['base_sha'])
        self.git('checkout', '-q', '--detach', ancestor)
        other = self.repo / 'other.mo'
        other.write_bytes(self.fake_compile(b'ancestor'))
        self.git('add', '.')
        self.git('commit', '-qm', 'other ancestor')
        self.git('branch', 'other-base')
        self.write_pair('head')
        other.write_bytes(self.fake_compile(b'head'))
        self.git('commit', '-qam', 'other head')
        head = self.git('rev-parse', 'HEAD')
        self.git('checkout', '-q', 'other-base')
        self.write_pair('target')
        other.write_bytes(self.fake_compile(b'target'))
        self.git('commit', '-qam', 'other target')
        with self.assertRaisesRegex(ValueError, 'Binary conflict: .*other.mo'):
            m.merge_tree(self.repo, {'sha': head, 'base_sha': self.git('rev-parse', 'HEAD'),
                                     'gettext_merge': True})

    def test_regeneration_and_independent_validation(self):
        self.baseline()
        with patch.object(m, 'compiled_gettext', side_effect=self.fake_compile):
            expected = m.regenerate(self.repo, self.task)
            self.assertEqual(self.mo.read_bytes(), self.fake_compile(self.po.read_bytes()))
            self.assertEqual(m.validate(self.repo, self.task), expected)
            self.mo.write_bytes(self.fake_compile(b'tampered'))
            self.git('add', m.GETTEXT_MO)
            with self.assertRaisesRegex(ValueError, 'differs'):
                m.validate(self.repo, self.task)

    def test_unchanged_generated_binary_can_be_verified(self):
        self.baseline()
        # A valid resolution may equal the head translation and therefore
        # need no binary patch; the staged artifact is still checked.
        self.po.write_bytes(self.source('head'))
        self.git('add', m.GETTEXT_PO)
        with patch.object(m, 'compiled_gettext', side_effect=self.fake_compile):
            m.regenerate(self.repo, self.task)
            self.assertEqual(self.git('diff', '--cached', '--name-only'), m.GETTEXT_PO)
            m.validate(self.repo, self.task)

    def test_unrelated_change_and_wrong_mode_rejected(self):
        self.baseline()
        extra = self.repo / 'unexpected.bin'
        extra.write_bytes(b'\0unrelated')
        self.git('add', '.')
        with self.assertRaisesRegex(ValueError, 'all and only'):
            m.regenerate(self.repo, self.task)
        extra.unlink()
        self.git('add', '.')
        self.git('update-index', '--chmod=+x', m.GETTEXT_MO)
        with self.assertRaisesRegex(ValueError, 'file type or removed'):
            m.regenerate(self.repo, self.task)


    @staticmethod
    def ledger(value, target='GET /api/test [response 200]: field', *, duplicate=False):
        entry = {'id': value, 'kind': 'property-type-change', 'target': target,
                 'refs': ['#1']}
        return json.dumps({'note': value, 'exceptions': [entry, entry] if duplicate else [entry]},
                          indent=2).encode() + b'\n'

    def ledger_fixture(self, *, head_target=None, duplicate=False):
        ancestor = self.git('merge-base', self.task['sha'], self.task['base_sha'])
        self.git('checkout', '-q', '--detach', ancestor)
        path = self.repo / m.RELEASE_LEDGER
        path.parent.mkdir(parents=True)
        path.write_bytes(self.ledger('ancestor'))
        self.git('add', '.')
        self.git('commit', '-qm', 'ancestor ledger')
        self.git('branch', 'ledger-base')
        self.write_pair('head')
        path.write_bytes(self.ledger('head', head_target or 'GET /api/test [response 200]: field',
                                     duplicate=duplicate))
        self.git('commit', '-qam', 'head ledger')
        head = self.git('rev-parse', 'HEAD')
        self.git('checkout', '-q', 'ledger-base')
        self.write_pair('target')
        path.write_bytes(self.ledger('target'))
        self.git('commit', '-qam', 'target ledger')
        self.task = {'sha': head, 'base_sha': self.git('rev-parse', 'HEAD'),
                     'gettext_merge': True, 'release_ledger_keep_target': True}
        return path

    def ledger_baseline(self):
        path = self.ledger_fixture()
        tree, paths = m.merge_tree(self.repo, self.task)
        self.assertEqual(paths, {m.GETTEXT_PO: '100644', m.GETTEXT_MO: '100644',
                                 m.RELEASE_LEDGER: '100644'})
        commit = self.git('commit-tree', tree, '-p', self.task['sha'],
                          '-p', self.task['base_sha'], '-m', 'baseline')
        self.git('checkout', '-q', '--detach', commit)
        self.po.write_bytes(self.source('resolved'))
        self.git('add', m.GETTEXT_PO)
        return path

    def test_release_ledger_exact_target_is_preserved_and_verified(self):
        path = self.ledger_baseline()
        with patch.object(m, 'compiled_gettext', side_effect=self.fake_compile):
            expected = m.regenerate(self.repo, self.task)
            self.assertEqual(path.read_bytes(), self.ledger('target'))
            self.assertEqual(m.validate(self.repo, self.task), expected)
            # Even a same-target change to refs, notes or IDs is not accepted.
            path.write_bytes(self.ledger('invented-review'))
            self.git('add', m.RELEASE_LEDGER)
            with self.assertRaisesRegex(ValueError, 'exact reviewed target'):
                m.validate(self.repo, self.task)

    def test_release_ledger_model_cannot_edit_or_invent_waiver(self):
        path = self.ledger_baseline()
        path.write_bytes(self.ledger('invented-review'))
        self.git('add', m.RELEASE_LEDGER)
        with patch.object(m, 'compiled_gettext', side_effect=self.fake_compile):
            with self.assertRaisesRegex(ValueError, 'exact reviewed target'):
                m.regenerate(self.repo, self.task)

    def test_release_ledger_requires_explicit_opt_in(self):
        self.ledger_fixture()
        with self.assertRaisesRegex(ValueError, 'Protected'):
            m.merge_tree(self.repo, {k: v for k, v in self.task.items()
                                     if k != 'release_ledger_keep_target'})

    def test_release_ledger_different_targets_require_human_resolution(self):
        self.ledger_fixture(head_target='PATCH /api/other')
        with self.assertRaisesRegex(ValueError, 'targets differ'):
            m.merge_tree(self.repo, self.task)

    def test_release_ledger_wildcards_rejected(self):
        self.ledger_fixture(head_target='GET /api/*')
        with self.assertRaisesRegex(ValueError, 'non-exact'):
            m.merge_tree(self.repo, self.task)

    def test_release_ledger_duplicate_entries_rejected(self):
        self.ledger_fixture(duplicate=True)
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            m.merge_tree(self.repo, self.task)

    def test_native_recovery_manifest_conflict_stays_protected(self):
        ancestor = self.git('merge-base', self.task['sha'], self.task['base_sha'])
        self.git('checkout', '-q', '--detach', ancestor)
        path = self.repo / m.RECOVERY_MANIFEST
        path.parent.mkdir(parents=True)
        path.write_text('{"scope":"ancestor"}\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'ancestor recovery manifest')
        self.git('branch', 'recovery-base')
        path.write_text('{"scope":"head"}\n')
        self.git('commit', '-qam', 'head manifest')
        head = self.git('rev-parse', 'HEAD')
        self.git('checkout', '-q', 'recovery-base')
        path.write_text('{"scope":"target"}\n')
        self.git('commit', '-qam', 'target manifest')
        with self.assertRaisesRegex(ValueError, 'Protected'):
            m.merge_tree(self.repo, {'sha': head, 'base_sha': self.git('rev-parse', 'HEAD')})

    def test_release_ledger_duplicate_json_fields_rejected(self):
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            m.exact_exception_keys(b'{"note":"one","note":"two","exceptions":[]}')

    def test_release_ledger_reconstruction_keeps_exact_tree(self):
        self.ledger_baseline()
        with patch.object(m, 'compiled_gettext', side_effect=self.fake_compile):
            expected = m.regenerate(self.repo, self.task)
            proposed = subprocess.check_output(
                ['git', 'diff', '--cached', '--binary', '--full-index', 'HEAD'], cwd=self.repo)
            target = Path(self.temp.name) / 'ledger-reconstructed'
            native_git = m.git
            def local_origin(repo, *args, **kwargs):
                if args[:3] == ('remote', 'add', 'origin'):
                    args = (*args[:3], str(self.repo))
                return native_git(repo, *args, **kwargs)
            with patch.object(m, 'git', side_effect=local_origin):
                self.assertEqual(m.checkout(target, self.task), [m.GETTEXT_PO])
                subprocess.run(['git', 'apply', '--index', '--binary'], cwd=target,
                               input=proposed, check=True)
                self.assertEqual(m.validate(target, self.task), expected)

    def test_compiler_failure_is_not_accepted(self):
        with patch.object(m.subprocess, 'run', side_effect=OSError('untrusted path')):
            with self.assertRaisesRegex(ValueError, '^Trusted gettext compilation failed$'):
                m.compiled_gettext(self.source('valid'))

    @unittest.skipUnless(Path('/usr/bin/msgfmt').is_file(), 'installed msgfmt unavailable')
    def test_real_compiler_roundtrip_and_reproducibility(self):
        import gettext
        import io
        self.baseline()
        expected = m.regenerate(self.repo, self.task)
        output = self.mo.read_bytes()
        self.assertEqual(gettext.GNUTranslations(io.BytesIO(output)).gettext('test'), 'resolved')
        self.assertEqual(output, m.compiled_gettext(self.po.read_bytes()))
        self.assertEqual(m.validate(self.repo, self.task), expected)
        proposed = subprocess.check_output(
            ['git', 'diff', '--cached', '--binary', '--full-index', 'HEAD'], cwd=self.repo)
        target = Path(self.temp.name) / 'reconstructed'
        native_git = m.git
        def local_origin(repo, *args, **kwargs):
            if args[:3] == ('remote', 'add', 'origin'):
                args = (*args[:3], str(self.repo))
            return native_git(repo, *args, **kwargs)
        with patch.object(m, 'git', side_effect=local_origin):
            self.assertEqual(m.checkout(target, self.task), [m.GETTEXT_PO])
            subprocess.run(['git', 'apply', '--index', '--binary'], cwd=target,
                           input=proposed, check=True)
            self.assertEqual(m.validate(target, self.task), expected)
