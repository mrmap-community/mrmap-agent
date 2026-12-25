"""Regression coverage for the masked phase-log failure report (no live calls)."""
import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout

import phase_report


class PhaseReportTests(unittest.TestCase):
    def write(self, text):
        handle = tempfile.NamedTemporaryFile('w', delete=False, suffix='.log')
        handle.write(text)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def capture(self, path):
        out = io.StringIO()
        with redirect_stdout(out):
            phase_report.report(path, 'work-1')
        return out.getvalue()

    def test_only_diagnostic_lines_are_emitted(self):
        path = self.write('installing wheels\nresolved 412 packages\n'
                          'Traceback (most recent call last):\n'
                          'error: patch failed: .github/workflows/release.yml\n')
        lines = self.capture(path).splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(line.startswith('phase-report[work-1]:') for line in lines))

    def test_credentials_are_masked(self):
        path = self.write('gh auth failed with ghs_SECRETSECRETSECRET\n'
                          'connect failed DB_PASSWORD=hunter2\n'
                          'fatal: Authorization: Bearer abcdef123456\n')
        joined = self.capture(path)
        self.assertNotIn('ghs_SECRETSECRETSECRET', joined)
        self.assertNotIn('hunter2', joined)
        self.assertNotIn('abcdef123456', joined)
        self.assertIn('***', joined)

    def test_emission_is_bounded_and_width_truncated(self):
        path = self.write(''.join(f'error line {i}\n' for i in range(50))
                          + 'x' * 500 + ' failed\n')
        lines = self.capture(path).splitlines()
        self.assertLessEqual(len(lines), phase_report.LIMIT)
        self.assertTrue(all(len(line) <= len('phase-report[work-1]: ') + phase_report.WIDTH
                            for line in lines))

    def test_conflict_and_protected_lines_are_emitted(self):
        # The deterministic-conflict routing depends on these lines surviving
        # the KEEP filter: without them #743/#1694 would fail silently again.
        path = self.write("ValueError: Binary conflict: 'backend/locale/de/LC_MESSAGES/django.mo'\n"
                          "error: protected path in patch: .github/workflows/release.yml\n"
                          'merging files normally\n')
        lines = self.capture(path).splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(any('Binary conflict' in line for line in lines))
        self.assertTrue(any('protected path' in line for line in lines))

    def test_missing_file_is_silent(self):
        self.assertEqual(self.capture('/nonexistent/phase.log'), '')

    def test_binary_garbage_never_raises(self):
        handle = tempfile.NamedTemporaryFile(delete=False, suffix='.log')
        handle.write(b'\x00\x01error\xff binary \x02\x03')
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        self.assertIn('error', self.capture(handle.name))


if __name__ == '__main__':
    unittest.main()
