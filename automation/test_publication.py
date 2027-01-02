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
    def test_failure_messages_are_bounded(self):
        for error, expected in (
            (publication.Finding({b'internal-endpoint', b'untrusted'}), 'finding internal-endpoint, other-secret-rule'),
            (publication.ScannerError('untrusted'), 'scanner unavailable, invalid or failed'),
            (subprocess.TimeoutExpired('untrusted', 130), 'scanner timeout'),
            (publication.Rejected('untrusted'), 'input validation failed'),
            (OSError('untrusted'), 'I/O failure'),
            (RuntimeError('untrusted'), 'internal error'),
        ):
            self.assertEqual(publication.failure_reason(error), expected)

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
                match = re.search(r'publication\.py"? scan (.*)$', line)
                if not match:
                    continue
                count += 1
                args = shlex.split(match[1])
                for enabled in (False, True) if '${merge_args[@]}' in args else (False,):
                    argv = ['publication', 'scan']
                    target = 'b' * 40
                    for arg in args:
                        if arg == '${merge_args[@]}':
                            if enabled:
                                argv.extend(['--merge-target-sha', target])
                        else:
                            argv.append(values.get(arg, arg))
                    with self.subTest(path=path, line=line, enabled=enabled), \
                            patch('sys.argv', argv), \
                            patch.object(publication, 'scan') as scan, \
                            contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(publication.main(), 0)
                        binary = (Path(values['$scanner']) if '--binary' in argv
                                  else Path('/opt/mrmap-security/gitleaks'))
                        expected = ([Path(values['$PAYLOAD'])], binary, values['$BASE_SHA'])
                        scan.assert_called_once_with(*expected, *([target] if enabled else []))
        self.assertEqual(count, 5)

    def test_native_merge_target_is_wired_to_every_task_scan(self):
        root = Path(__file__).resolve().parents[1]
        task = (root / '.github/workflows/task.yml').read_text()
        action = (root / '.github/actions/publication-gate/action.yml').read_text()
        legacy = (root / '.github/workflows/preflight.yml').read_text()
        self.assertEqual(task.count('MERGE_TARGET_SHA: ${{ fromJSON('), 2)
        self.assertEqual(task.count('merge-target-sha: ${{ fromJSON('), 3)
        self.assertEqual(task.count('merge_args+=(--merge-target-sha "$MERGE_TARGET_SHA")'), 2)
        self.assertEqual(task.count('python3 "$MERGE_HELPER" regenerate .'), 2)
        self.assertEqual(task.count('# Freeze only a verified native generated merge candidate.'), 2)
        self.assertEqual(action.count('"${merge_args[@]}"'), 2)
        self.assertIn('MERGE_TARGET_SHA: ${{ inputs.merge-target-sha }}', action)
        self.assertEqual(legacy.count('Gettext conflict requires the native task workflow.'), 2)

    def test_cli_never_discloses_error_or_secret(self):
        output = io.StringIO()
        with patch('sys.argv', ['publication', 'scan', 'missing', '--binary', '/missing/scanner']), contextlib.redirect_stdout(output):
            self.assertEqual(publication.main(), 1)
        self.assertEqual(output.getvalue(), 'Publication blocked: scanner unavailable, invalid or failed.\n')


class CredentialExemption(unittest.TestCase):
    """No scanner needed: path matching and the text-patch credential redaction."""

    @staticmethod
    def diff(path, lines):
        return (b'diff --git a/' + path + b' b/' + path + b'\nindex ' + b'a' * 40 + b'..' +
                b'b' * 40 + b' 100644\n--- a/' + path + b'\n+++ b/' + path +
                b'\n@@ -1 +1,' + str(len(lines)).encode() + b' @@\n' +
                b''.join(b'+' + line + b'\n' for line in lines))

    def test_is_exempt_matches_test_owned_paths(self):
        for name in ('tests/performance/load.js', 'a/tests/performance/k6/x.js',
                     'k6/main.js', 'backend/tests/fixtures/users.json',
                     'registry/app_test.py', 'frontend/src/dashboard.spec.ts',
                     'scripts/http_process_bench.py'):
            with self.subTest(name=name):
                self.assertTrue(publication.is_exempt(name))

    def test_is_exempt_rejects_other_paths(self):
        for name in ('backend/extras/settings.py', 'scripts/other.py', 'README.md',
                     'tests/performance_notes.md', 'scripts/http_process_bench.pyx',
                     'tests/performance', 'fixtures.txt', 'src/app.tsx',
                     'registry/tests_query_performance.py', 'passwords.txt',
                     'backend/tests/django/extras/test_ssrf_host_policy.py'):
            with self.subTest(name=name):
                self.assertFalse(publication.is_exempt(name))

    def test_redact_only_blanks_credential_assignment_on_test_files(self):
        noisy = b'const apiKey = "aaaaaaaaaaaaaaaaaaaa1234";'
        secret = b'token = "gh' + b'p_Ab9kLm2Np3Qr4St5Uv6Wx7Yz8Cd9Ef0Gh1Ij"'
        patch = (self.diff(b'tests/performance/load.js', [noisy, secret])
                 + self.diff(b'backend/app.py', [noisy]))
        redacted = publication.redact_credentials(patch)
        # Test-file credential-assignment line is blanked below the rule threshold;
        # its real high-entropy secret value is left untouched for upstream detectors.
        self.assertIn(b'+const apiKey = "redacted";', redacted)
        self.assertIn(secret, redacted)
        # The non-test file keeps its credential-assignment line verbatim.
        self.assertIn(b'+const apiKey = "aaaaaaaaaaaaaaaaaaaa1234";', redacted)
        # Non-patch input is returned unchanged.
        self.assertEqual(publication.redact_credentials(b'not a diff'), b'not a diff')


class NativeMergeBinaryPatch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git('init', '-q')
        self.git('config', 'user.name', 'test')
        self.git('config', 'user.email', 'test@example.invalid')
        (self.repo / 'conflict.txt').write_text('ancestor\n')
        (self.repo / 'payload.bin').write_bytes(b'\0ancestor\0')
        ancestor = self.commit('ancestor')
        (self.repo / 'conflict.txt').write_text('head\n')
        self.head = self.commit('head')
        self.git('checkout', '--detach', ancestor)
        (self.repo / 'conflict.txt').write_text('target\n')
        (self.repo / 'payload.bin').write_bytes(b'\0target\0')
        self.target = self.commit('target')
        # The real merge tree contains the target-side binary and text markers.
        result = subprocess.run(['git', 'merge-tree', '--write-tree', '-z',
                                 self.head, self.target], cwd=self.repo,
                                stdout=subprocess.PIPE)
        self.assertEqual(result.returncode, 1)
        tree = result.stdout.split(b'\0', 1)[0].decode()
        baseline = self.git('commit-tree', tree, '-p', self.head, '-p', self.target,
                            '-m', 'native merge baseline').decode().strip()
        self.git('checkout', '--detach', baseline)
        self.policy = patch.object(publication, 'BASE_REPOSITORY', str(self.repo))
        self.policy.start()
        self.addCleanup(self.policy.stop)

    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.repo,
                                       stderr=subprocess.DEVNULL)

    def commit(self, message):
        self.git('add', '.')
        self.git('commit', '-qm', message)
        return self.git('rev-parse', 'HEAD').decode().strip()

    def patch_bytes(self, content):
        (self.repo / 'payload.bin').write_bytes(content)
        (self.repo / 'conflict.txt').write_text('resolved\n')
        self.git('add', '.')
        return self.git('diff', '--cached', '--binary', '--full-index', 'HEAD')

    def test_exact_native_merge_baseline_required(self):
        content = b'\0resolved binary\0'
        data = self.patch_bytes(content)
        with self.assertRaises(subprocess.CalledProcessError):
            publication.binary_contents(data, self.head)
        self.assertIn(content, publication.binary_contents(data, self.head, self.target))
        with self.assertRaises(publication.Rejected):
            publication.binary_contents(data, self.head, self.head)
        with self.assertRaises(publication.Rejected):
            publication.binary_contents(data, self.head, 'invalid')

    def test_cli_passes_pinned_target_to_scanner(self):
        argv = ['publication', 'scan', 'candidate.patch', '--base-sha', self.head,
                '--merge-target-sha', self.target]
        with patch('sys.argv', argv), patch.object(publication, 'scan') as scan, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(publication.main(), 0)
        scan.assert_called_once_with([Path('candidate.patch')],
                                     Path('/opt/mrmap-security/gitleaks'),
                                     self.head, self.target)

    def test_binary_secret_in_native_merge_patch_still_rejected(self):
        binary = Path(os.environ.get('GITLEAKS_TEST_BINARY', '/opt/mrmap-security/gitleaks'))
        if not binary.exists():
            self.skipTest('Pinned scanner unavailable')
        candidate = self.root / 'candidate.patch'
        candidate.write_bytes(self.patch_bytes(b'\0clean bytes\0'))
        publication.scan([candidate], binary, self.head, self.target)
        synthetic = b'gh' + b'p_' + b'Ab9kLm2Np3Qr4St5Uv6Wx7Yz8Cd9Ef0Gh1Ij'
        candidate.write_bytes(self.patch_bytes(b'\0' + synthetic + b'\0'))
        with self.assertRaises(publication.Finding):
            publication.scan([candidate], binary, self.head, self.target)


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

    def patch_bytes(self, path, lines):
        return (b'diff --git a/' + path + b' b/' + path + b'\nindex ' + b'a' * 40 + b'..' +
                b'b' * 40 + b' 100644\n--- a/' + path + b'\n+++ b/' + path +
                b'\n@@ -1 +1,' + str(len(lines)).encode() + b' @@\n-old\n' +
                b''.join(b'+    ' + line + b'\n' for line in lines))

    def scan_patch(self, body, base='a' * 40):
        # The publication gate scans a candidate patch file as one blob; a recognised
        # patch name plus a 40-hex base is what enables the test-path relaxation.
        f = self.payload / 'candidate.patch'
        f.write_bytes(body)
        publication.scan([self.payload], self.binary, base)

    def test_credential_assignment_exempt_on_test_patch(self):
        noisy = self.patch_bytes(b'tests/performance/load.js',
                                 [b'const apiKey = "aaaaaaaaaaaaaaaaaaaa1234";'])
        self.scan_patch(noisy)  # must not raise

    def test_credential_assignment_still_blocks_outside_test_paths_in_patch(self):
        noisy = self.patch_bytes(b'backend/extras/settings.py',
                                 [b'const apiKey = "aaaaaaaaaaaaaaaaaaaa1234";'])
        with self.assertRaises(publication.Finding):
            self.scan_patch(noisy)

    def test_real_secret_and_header_still_block_on_test_path_in_patch(self):
        for line in (self.secret, b'Authorization: Bearer A9b8C7d6E5f4G3h2',
                     b'http://10.23.42.5:8080/v1'):
            with self.subTest(kind=line[:12]), self.assertRaises(publication.Finding):
                self.scan_patch(self.patch_bytes(b'tests/performance/load.js', [line]))

    def test_six_reviewed_lines_pass_only_in_the_correct_patch(self):
        data = b''.join(self.patch_bytes(path, sorted(lines)) for path, lines in publication.EXAMPLES.items())
        self.assertEqual(sum(map(len, publication.EXAMPLES.values())), 6)
        for name in ('candidate.patch', 'mrmap-123-1-742.patch', 'repair-123-1-743-0.patch'):
            f = self.payload / name
            f.write_bytes(data)
            publication.scan([self.payload] if name == 'candidate.patch' else [f], self.binary, 'a' * 40)
            self.assertEqual(f.read_bytes(), data)
        with self.assertRaises(publication.Finding):
            publication.scan([f], self.binary)
        # A failed second scan must never grant the exception.
        blocked = subprocess.CompletedProcess([], 23, stdout=b'internal-endpoint\n')
        error = subprocess.CompletedProcess([], 2, stdout=b'')
        with patch.object(publication.subprocess, 'run', side_effect=[blocked, error]), self.assertRaises(publication.ScannerError):
            publication.scan([f], self.binary, 'a' * 40)
        log = self.payload / 'backend.log'
        log.write_bytes(data)
        with self.assertRaises(publication.Finding):
            publication.scan([self.payload], self.binary, 'a' * 40)

    def test_fixture_cannot_hide_other_endpoints_or_credentials(self):
        path = b'backend/tests/django/extras/test_ssrf_host_policy.py'
        literal, = publication.EXAMPLES[path]
        valid = self.patch_bytes(path, [literal])
        f = self.payload / 'candidate.patch'
        for data in (self.patch_bytes(b'backend/settings.py', [literal]),
                     self.patch_bytes(path, [literal.replace(b'0.9', b'0.8')]),
                     self.patch_bytes(path, [literal + b' # changed']),
                     self.patch_bytes(path, [literal, b'http://10.0.0.9/private']),
                     valid + self.patch_bytes(b'backend/app.py', [literal]),
                     valid.replace(b'@@ -1 +1,1', b'@@ -1 +1,2'),
                     valid.replace(b'+++ b/', b'+++ b/other/'),
                     self.patch_bytes(path, [literal, self.secret])):
            f.write_bytes(data)
            with self.subTest(case=len(data)), self.assertRaises(publication.Finding):
                publication.scan([f], self.binary, 'a' * 40)

    def test_context_and_deleted_examples_and_malformed_hunks(self):
        path = b'backend/MrMap/settings.py'
        line = b'# configure your proxy like "http://10.0.0.1:8080"'
        patch_data = self.patch_bytes(path, [line])
        for hunk in (b'@@ -1 +0,0 @@\n-' + line,
                     b'@@ -1 +1,2 @@\n ' + line + b'\n+more',
                     b'@@ -1 +1 @@\n-old\n+new\n@@ -9 +9 @@\n-old\n+' + line):
            data = patch_data.split(b'@@')[0] + hunk + b'\n'
            self.assertNotIn(b'http://', publication.fixture_view(data))
        for bad in (b'garbage', b'@@ -1 +1 @@\n+' + line, b'@@ -0,0 +1 @@\n!' + line):
            data = patch_data.split(b'@@')[0] + bad + b'\n'
            self.assertEqual(publication.fixture_view(data), data)

    def test_cli_classifies_findings_without_leaking_data(self):
        f = self.payload / 'sensitive-name.log'
        for data, expected in ((b'http://10.9.8.7/secret', 'internal-endpoint'),
                               (self.secret, 'other-secret-rule'),
                               (b'GIT binary patch\nliteral 123\n', 'binary patch reconstruction failed')):
            f.write_bytes(data)
            output = io.StringIO()
            with patch('sys.argv', ['publication', 'scan', str(f), '--binary', str(self.binary)]), \
                    contextlib.redirect_stdout(output):
                self.assertEqual(publication.main(), 1)
            self.assertIn(expected, output.getvalue())
            self.assertNotIn(f.name, output.getvalue())
            self.assertNotIn(data.decode().splitlines()[0], output.getvalue())

    def test_negative_control(self):
        self.scan(b'ordinary patch and useful diagnostic: frontend-lint exit 1')

    def test_loopback_and_documentation_endpoints_are_publishable(self):
        self.scan(b'+ http://localhost:8000/docs https://127.0.0.1:8080/v1 '
                  b'http://127.0.0.2 https://[::1]:8443 https://example.local:8443/path '
                  b'https://api.example.org http://192.0.2.10 https://demo.example')

    def test_example_exception_is_limited_to_one_endpoint_match(self):
        for url in (b'https://db.local', b'https://api.example.local',
                    b'https://example.local.internal', b'http://localhost.corp.local',
                    b'https://192.168.1.1', b'http://172.16.0.5',
                    b'http://10.23.42.5', b'https://SERVICE.INTERNAL'):
            with self.subTest(url=url), self.assertRaises(publication.Rejected):
                self.scan(b'+ https://example.local:8080/docs ' + url)

    def test_loopback_and_example_urls_do_not_suppress_secrets(self):
        for url in (b'http://localhost/', b'https://example.local/'):
            with self.subTest(url=url), self.assertRaises(publication.Rejected):
                self.scan(url + self.secret)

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

    def test_native_publisher_passes_both_pins_and_fails_closed(self):
        import agent
        import json
        with tempfile.TemporaryDirectory() as tmp:
            patch_file = Path(tmp) / 'candidate.patch'
            patch_file.write_text('candidate')
            task = {'issue': 7, 'kind': 'conflict', 'gettext_merge': True,
                    'sha': 'a' * 40, 'base_sha': 'b' * 40}
            with patch.dict(os.environ, {'TASK': json.dumps(task), 'WORK_RESULT': 'success', 'PATCH': str(patch_file)}), \
                    patch.object(agent, 'candidate', return_value=task), \
                    patch.object(agent, 'scan_for_publication', side_effect=ValueError('scanner failure')) as scan, \
                    patch.object(agent, 'pause') as pause, patch.object(agent, 'git') as git:
                agent.publish()
                scan.assert_called_once_with(patch_file, task['sha'], task['base_sha'])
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
