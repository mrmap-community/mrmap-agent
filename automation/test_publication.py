"""Exercise the actual scanner and hostile publication payloads."""
import base64
import contextlib
import importlib.util
import io
import os
from pathlib import Path
import re
import shlex
import subprocess
import tarfile
import tempfile
import unittest
import zipfile
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('publication', Path(__file__).resolve().parents[1] / 'docker/runner/publication.py')
publication = importlib.util.module_from_spec(spec)
spec.loader.exec_module(publication)


class PublicationPolicy(unittest.TestCase):
    def test_missing_and_modified_scanner_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / 'scanner'
            with self.assertRaises(publication.Rejected):
                publication.scan([], binary)
            binary.write_bytes(b'#!/bin/sh\nexit 0\n')
            binary.chmod(0o755)
            with self.assertRaises(publication.Rejected):
                publication.scan([], binary)

    def test_workflow_scan_commands_parse_with_paths_and_options(self):
        root = Path(__file__).resolve().parents[1]
        paths = ('.github/workflows/task.yml',
                 '.github/workflows/preflight.yml',
                 '.github/actions/publication-gate/action.yml')
        values = {'$PAYLOAD': '/tmp/payload with spaces', '$BASE_SHA': 'a' * 40,
                  '$scanner': '/tmp/test scanner'}
        count = 0
        for path in paths:
            for line in (root / path).read_text().splitlines():
                match = re.search(r'publication\.py"? scan (.*)
        output = io.StringIO()
        with patch('sys.argv', ['publication', 'scan', 'missing']), contextlib.redirect_stdout(output):
            self.assertEqual(publication.main(), 1)
        self.assertEqual(output.getvalue(), 'Publication blocked: secret scan or input validation failed.\n')


class ActualScanner(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary = Path(os.environ.get('GITLEAKS_TEST_BINARY', '/opt/mrmap-security/gitleaks'))
        if not cls.binary.exists():
            raise unittest.SkipTest('Pinned scanner unavailable; scanner integration not executed')
        publication.scanner(cls.binary)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.payload = self.root / 'payload'
        self.payload.mkdir()
        # Assemble the synthetic token at runtime, never commit a usable token.
        self.secret = ('gh' + 'p_' + 'Ab9kLm2Np3Qr4St5Uv6Wx7Yz8Cd9Ef0Gh1Ij').encode()

    def scan(self, data, name='file.txt'):
        (self.payload / name).write_bytes(data)
        publication.scan([self.payload], self.binary)

    def test_negative_control(self):
        self.scan(b'ordinary patch and useful diagnostic: frontend-lint exit 1')

    def test_cli_scan_with_payload_and_options(self):
        (self.payload / 'file.txt').write_text('ordinary patch')
        with patch('sys.argv', ['publication', 'scan', str(self.payload),
                                '--binary', str(self.binary), '--base-sha', 'a' * 40]), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(publication.main(), 0)

    def test_plain_encoded_and_binary_secrets(self):
        for data in (self.secret, base64.b64encode(self.secret), b'\x00\x01' + self.secret + b'\x00', b'\xff' + self.secret, self.secret.decode().encode('utf-16-le')):
            with self.subTest(kind=len(data)), self.assertRaises(publication.Rejected):
                self.scan(data)

    def test_authorization_and_private_endpoint(self):
        for data in (b'Authorization: Bearer ' + b'A9b8C7d6E5f4G3h2', b'http://10.23.42.5:8080/v1'):
            with self.assertRaises(publication.Rejected):
                self.scan(data)

    def test_project_allowlists_and_inline_suppressions_ignored(self):
        (self.payload / '.gitleaks.toml').write_text('[allowlist]\nregexes=[".*"]\n')
        (self.payload / '.gitleaksignore').write_text('*')
        with patch.dict(os.environ, {'GITLEAKS_CONFIG': '/invalid'}), self.assertRaises(publication.Rejected):
            self.scan(self.secret + b' # gitleaks:allow')

    def test_nested_archives(self):
        out = io.BytesIO()
        with zipfile.ZipFile(out, 'w') as archive:
            archive.writestr('nested.txt', self.secret)
        with self.assertRaises(publication.Rejected):
            self.scan(out.getvalue(), 'archive.zip')
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode='w:gz') as archive:
            entry = tarfile.TarInfo('payload')
            entry.size = len(self.secret)
            archive.addfile(entry, io.BytesIO(self.secret))
        with self.assertRaises(publication.Rejected):
            self.scan(out.getvalue(), 'archive.tar.gz')

    def test_symlink_rejected(self):
        (self.payload / 'link').symlink_to('/etc/passwd')
        with self.assertRaises(publication.Rejected):
            publication.scan([self.payload], self.binary)

    def test_opaque_binary_patch_rejected(self):
        with self.assertRaises(publication.Rejected):
            self.scan(b'GIT binary patch\nliteral 123\ncompressed')

    def test_scanner_errors_and_timeouts_fail_closed(self):
        (self.payload / 'file').write_text('clean')
        for failure in (subprocess.CompletedProcess([], 2), subprocess.TimeoutExpired('scanner', 1)):
            kwargs = {'side_effect': failure} if isinstance(failure, Exception) else {'return_value': failure}
            with patch.object(publication.subprocess, 'run', **kwargs), self.assertRaises(Exception):
                publication.scan([self.payload], self.binary)


class ApprovalAuthorization(unittest.TestCase):
    def test_external_actor_missing_history_and_revoked_permission(self):
        import agent
        event = {'event': 'labeled', 'label': {'name': agent.APPROVED}, 'actor': {'login': 'external'}}
        for replies in ([[]], [[event], {'permission': 'read'}], [[event], None], [[dict(event, event='unlabeled')]]):
            with patch.object(agent, 'api', side_effect=replies):
                self.assertFalse(agent.authorized_approval(7))

    def test_authorized_maintainer(self):
        import agent
        event = {'event': 'labeled', 'label': {'name': agent.APPROVED}, 'actor': {'login': 'maintainer'}}
        with patch.object(agent, 'api', side_effect=[[event], {'permission': 'write'}]):
            self.assertTrue(agent.authorized_approval(7))

    def test_binary_patch_reconstructed_and_scanned(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            repo.mkdir()
            def git(*args):
                return subprocess.check_output(['git', *args], cwd=repo)
            git('init', '-q')
            git('config', 'user.name', 'test')
            git('config', 'user.email', 'test@example.invalid')
            file = repo / 'payload.bin'
            file.write_bytes(b'\x00original\x00')
            git('add', '.')
            git('commit', '-qm', 'base')
            base = git('rev-parse', 'HEAD').decode().strip()
            binary = Path(os.environ.get('GITLEAKS_TEST_BINARY', '/opt/mrmap-security/gitleaks'))
            if not binary.exists():
                self.skipTest('Pinned scanner unavailable')
            for secret, allowed in ((b'clean binary contents', True), (b'gh' + b'p_' + b'Ab9kLm2Np3Qr4St5Uv6Wx7Yz8Cd9Ef0Gh1Ij', False)):
                file.write_bytes(b'\x00' + secret + b'\x00')
                git('add', '.')
                patch_file = Path(tmp) / 'candidate.patch'
                patch_file.write_bytes(git('diff', '--cached', '--binary', '--full-index', 'HEAD'))
                with patch.object(publication, 'BASE_REPOSITORY', str(repo)):
                    if allowed:
                        publication.scan([patch_file], binary, base)
                    else:
                        with self.assertRaises(publication.Rejected):
                            publication.scan([patch_file], binary, base)

    def test_publisher_stops_before_git_when_scan_fails(self):
        import agent
        import json
        with tempfile.TemporaryDirectory() as tmp:
            patch_file = Path(tmp) / 'candidate.patch'
            patch_file.write_text('candidate')
            task = {'issue': 7, 'kind': 'ci', 'sha': 'a' * 40}
            with patch.dict(os.environ, {'TASK': json.dumps(task), 'WORK_RESULT': 'success', 'PATCH': str(patch_file)}), \
                    patch.object(agent, 'candidate', return_value=task), \
                    patch.object(agent, 'scan_for_publication', side_effect=ValueError('scanner failure')), \
                    patch.object(agent, 'pause') as pause, patch.object(agent, 'git') as git:
                agent.publish()
                git.assert_not_called()
                pause.assert_called_once_with(7, 'Publication secret scan failed')

    def test_decoded_binary_content_is_not_overwritten_by_parent_patch(self):
        binary = Path(os.environ.get('GITLEAKS_TEST_BINARY', '/opt/mrmap-security/gitleaks'))
        if not binary.exists():
            self.skipTest('Pinned scanner unavailable')
        with tempfile.TemporaryDirectory() as tmp:
            patch_file = Path(tmp) / 'candidate.patch'
            patch_file.write_text('GIT binary patch\nliteral 1\nencoded\n')
            synthetic = b'gh' + b'p_' + b'Ab9kLm2Np3Qr4St5Uv6Wx7Yz8Cd9Ef0Gh1Ij'
            # No NUL: this catches parent/child scratch-file collisions too.
            with patch.object(publication, 'binary_contents', return_value=[synthetic]), self.assertRaises(publication.Rejected):
                publication.scan([patch_file], binary, 'a' * 40)
, line)
                if not match:
                    continue
                count += 1
                argv = ['publication', 'scan', *[values.get(arg, arg)
                                                for arg in shlex.split(match[1])]]
                with self.subTest(path=path, line=line), \
                        patch('sys.argv', argv), \
                        patch.object(publication, 'scan') as scan, \
                        contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(publication.main(), 0)
                    binary = (Path(values['$scanner']) if '--binary' in argv
                              else Path('/opt/mrmap-security/gitleaks'))
                    scan.assert_called_once_with([Path(values['$PAYLOAD'])], binary,
                                                 values['$BASE_SHA'])
        self.assertEqual(count, 5)

    def test_cli_never_discloses_error_or_secret(self):
        output = io.StringIO()
        with patch('sys.argv', ['publication', 'scan', 'missing']), contextlib.redirect_stdout(output):
            self.assertEqual(publication.main(), 1)
        self.assertEqual(output.getvalue(), 'Publication blocked: secret scan or input validation failed.\n')


class ActualScanner(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary = Path(os.environ.get('GITLEAKS_TEST_BINARY', '/opt/mrmap-security/gitleaks'))
        if not cls.binary.exists():
            raise unittest.SkipTest('Pinned scanner unavailable; scanner integration not executed')
        publication.scanner(cls.binary)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.payload = self.root / 'payload'
        self.payload.mkdir()
        # Assemble the synthetic token at runtime, never commit a usable token.
        self.secret = ('gh' + 'p_' + 'Ab9kLm2Np3Qr4St5Uv6Wx7Yz8Cd9Ef0Gh1Ij').encode()

    def scan(self, data, name='file.txt'):
        (self.payload / name).write_bytes(data)
        publication.scan([self.payload], self.binary)

    def test_negative_control(self):
        self.scan(b'ordinary patch and useful diagnostic: frontend-lint exit 1')

    def test_plain_encoded_and_binary_secrets(self):
        for data in (self.secret, base64.b64encode(self.secret), b'\x00\x01' + self.secret + b'\x00', b'\xff' + self.secret, self.secret.decode().encode('utf-16-le')):
            with self.subTest(kind=len(data)), self.assertRaises(publication.Rejected):
                self.scan(data)

    def test_authorization_and_private_endpoint(self):
        for data in (b'Authorization: Bearer ' + b'A9b8C7d6E5f4G3h2', b'http://10.23.42.5:8080/v1'):
            with self.assertRaises(publication.Rejected):
                self.scan(data)

    def test_project_allowlists_and_inline_suppressions_ignored(self):
        (self.payload / '.gitleaks.toml').write_text('[allowlist]\nregexes=[".*"]\n')
        (self.payload / '.gitleaksignore').write_text('*')
        with patch.dict(os.environ, {'GITLEAKS_CONFIG': '/invalid'}), self.assertRaises(publication.Rejected):
            self.scan(self.secret + b' # gitleaks:allow')

    def test_nested_archives(self):
        out = io.BytesIO()
        with zipfile.ZipFile(out, 'w') as archive:
            archive.writestr('nested.txt', self.secret)
        with self.assertRaises(publication.Rejected):
            self.scan(out.getvalue(), 'archive.zip')
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode='w:gz') as archive:
            entry = tarfile.TarInfo('payload')
            entry.size = len(self.secret)
            archive.addfile(entry, io.BytesIO(self.secret))
        with self.assertRaises(publication.Rejected):
            self.scan(out.getvalue(), 'archive.tar.gz')

    def test_symlink_rejected(self):
        (self.payload / 'link').symlink_to('/etc/passwd')
        with self.assertRaises(publication.Rejected):
            publication.scan([self.payload], self.binary)

    def test_opaque_binary_patch_rejected(self):
        with self.assertRaises(publication.Rejected):
            self.scan(b'GIT binary patch\nliteral 123\ncompressed')

    def test_scanner_errors_and_timeouts_fail_closed(self):
        (self.payload / 'file').write_text('clean')
        for failure in (subprocess.CompletedProcess([], 2), subprocess.TimeoutExpired('scanner', 1)):
            kwargs = {'side_effect': failure} if isinstance(failure, Exception) else {'return_value': failure}
            with patch.object(publication.subprocess, 'run', **kwargs), self.assertRaises(Exception):
                publication.scan([self.payload], self.binary)


class ApprovalAuthorization(unittest.TestCase):
    def test_external_actor_missing_history_and_revoked_permission(self):
        import agent
        event = {'event': 'labeled', 'label': {'name': agent.APPROVED}, 'actor': {'login': 'external'}}
        for replies in ([[]], [[event], {'permission': 'read'}], [[event], None], [[dict(event, event='unlabeled')]]):
            with patch.object(agent, 'api', side_effect=replies):
                self.assertFalse(agent.authorized_approval(7))

    def test_authorized_maintainer(self):
        import agent
        event = {'event': 'labeled', 'label': {'name': agent.APPROVED}, 'actor': {'login': 'maintainer'}}
        with patch.object(agent, 'api', side_effect=[[event], {'permission': 'write'}]):
            self.assertTrue(agent.authorized_approval(7))

    def test_binary_patch_reconstructed_and_scanned(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            repo.mkdir()
            def git(*args):
                return subprocess.check_output(['git', *args], cwd=repo)
            git('init', '-q')
            git('config', 'user.name', 'test')
            git('config', 'user.email', 'test@example.invalid')
            file = repo / 'payload.bin'
            file.write_bytes(b'\x00original\x00')
            git('add', '.')
            git('commit', '-qm', 'base')
            base = git('rev-parse', 'HEAD').decode().strip()
            binary = Path(os.environ.get('GITLEAKS_TEST_BINARY', '/opt/mrmap-security/gitleaks'))
            if not binary.exists():
                self.skipTest('Pinned scanner unavailable')
            for secret, allowed in ((b'clean binary contents', True), (b'gh' + b'p_' + b'Ab9kLm2Np3Qr4St5Uv6Wx7Yz8Cd9Ef0Gh1Ij', False)):
                file.write_bytes(b'\x00' + secret + b'\x00')
                git('add', '.')
                patch_file = Path(tmp) / 'candidate.patch'
                patch_file.write_bytes(git('diff', '--cached', '--binary', '--full-index', 'HEAD'))
                with patch.object(publication, 'BASE_REPOSITORY', str(repo)):
                    if allowed:
                        publication.scan([patch_file], binary, base)
                    else:
                        with self.assertRaises(publication.Rejected):
                            publication.scan([patch_file], binary, base)

    def test_publisher_stops_before_git_when_scan_fails(self):
        import agent
        import json
        with tempfile.TemporaryDirectory() as tmp:
            patch_file = Path(tmp) / 'candidate.patch'
            patch_file.write_text('candidate')
            task = {'issue': 7, 'kind': 'ci', 'sha': 'a' * 40}
            with patch.dict(os.environ, {'TASK': json.dumps(task), 'WORK_RESULT': 'success', 'PATCH': str(patch_file)}), \
                    patch.object(agent, 'candidate', return_value=task), \
                    patch.object(agent, 'scan_for_publication', side_effect=ValueError('scanner failure')), \
                    patch.object(agent, 'pause') as pause, patch.object(agent, 'git') as git:
                agent.publish()
                git.assert_not_called()
                pause.assert_called_once_with(7, 'Publication secret scan failed')

    def test_decoded_binary_content_is_not_overwritten_by_parent_patch(self):
        binary = Path(os.environ.get('GITLEAKS_TEST_BINARY', '/opt/mrmap-security/gitleaks'))
        if not binary.exists():
            self.skipTest('Pinned scanner unavailable')
        with tempfile.TemporaryDirectory() as tmp:
            patch_file = Path(tmp) / 'candidate.patch'
            patch_file.write_text('GIT binary patch\nliteral 1\nencoded\n')
            synthetic = b'gh' + b'p_' + b'Ab9kLm2Np3Qr4St5Uv6Wx7Yz8Cd9Ef0Gh1Ij'
            # No NUL: this catches parent/child scratch-file collisions too.
            with patch.object(publication, 'binary_contents', return_value=[synthetic]), self.assertRaises(publication.Rejected):
                publication.scan([patch_file], binary, 'a' * 40)
