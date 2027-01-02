"""Workflow contracts plus executable tests for quarantined hostile output."""
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import yaml
import agent

ROOT = Path(__file__).resolve().parents[1]


class WorkflowSecurity(unittest.TestCase):
    def test_external_actions_are_pinned_and_no_target_trigger(self):
        for path in (ROOT / '.github/workflows').glob('*.yml'):
            data = yaml.safe_load(path.read_text())
            triggers = data.get('on', data.get(True, {}))
            self.assertNotIn('pull_request_target', triggers)
            for job in data['jobs'].values():
                for step in job.get('steps', []):
                    if step.get('uses', '').startswith('actions/'):
                        self.assertRegex(step['uses'], r'@[0-9a-f]{40}$')

    def test_controller_can_post_its_promised_human_handoff(self):
        # Production verification of #68 caught this: escalation, diagnosis-request
        # and pause comments plus labels are written by the discovery step with the
        # same app token it reads with. With read-only issue scopes every one of
        # those POSTs 403s silently and stalled work becomes invisible to humans
        # again - the exact failure these markers exist to prevent. Only trusted
        # controller code runs here; model-executing steps keep read-only scopes
        # and the reviewer plane publishes solely through its write-scoped step.
        workflows = ROOT / '.github/workflows'
        discover = yaml.safe_load((workflows / 'agent.yml').read_text())
        token = next(s['with'] for s in discover['jobs']['discover']['steps']
                     if str(s.get('uses', '')).startswith('actions/create-github-app-token'))
        self.assertEqual(token['permission-issues'], 'write')
        self.assertEqual(token['permission-contents'], 'read')
        self.assertEqual(token['permission-pull-requests'], 'read')
        self.assertEqual(token['permission-actions'], 'read')

    def test_reusable_task_only_maps_the_protected_environment_secret(self):
        workflows = ROOT / '.github/workflows'
        wrapper = yaml.safe_load((workflows / 'agent-work.yml').read_text())
        task = yaml.safe_load((workflows / 'task.yml').read_text())
        ci = yaml.safe_load((workflows / 'controller-tests.yml').read_text())
        self.assertEqual(wrapper[True]['workflow_call']['secrets'],
                         {'APP_PRIVATE_KEY': {'required': False}})
        self.assertEqual(wrapper['jobs']['task']['secrets'],
                         {'APP_PRIVATE_KEY': '${{ secrets.APP_PRIVATE_KEY }}'})
        self.assertEqual(task[True]['workflow_call']['secrets'],
                         {'APP_PRIVATE_KEY': {'required': True}})
        self.assertNotIn('secrets', ci['jobs']['dispatch-input-contract'])
        # escalate-conflict posts the deterministic-conflict pause with the
        # app token: same trust class as the publication jobs.
        trusted = {'prepare', 'refresh', 'publish', 'escalate-conflict'}
        for name, job in task['jobs'].items():
            with self.subTest(job=name):
                if name in trusted:
                    self.assertEqual(job['environment'], 'agent-github')
                    self.assertEqual(job['runs-on'], 'ubuntu-latest')
                    self.assertIn('secrets.APP_PRIVATE_KEY', json.dumps(job))
                else:
                    self.assertNotIn('environment', job)
                    self.assertNotIn('secrets.', json.dumps(job))

    def test_all_delegated_project_mcp_configs_use_a_positive_allowlist(self):
        workflows = ROOT / '.github/workflows'
        fixture = {'mcp': {'timeout': {'startup': 90000},
                           'servers': {name: {'type': 'local'} for name in
                                       ('orm-lens', 'playwright', 'context7', 'mui-mcp',
                                        'github', 'postgres', 'sonarqube', 'unknown',
                                        'grounded_docs')}},
                   'other': {'setting': True}}
        count = 0
        for filename in ('task.yml', 'preflight.yml', 'smoke.yml'):
            for line in (workflows / filename).read_text().splitlines():
                if 'opencode.json > "$work/opencode.json"' not in line:
                    continue
                count += 1
                command = shlex.split(line.strip())
                self.assertEqual(command[0], 'jq')
                result = subprocess.run(['jq', command[1]], input=json.dumps(fixture),
                                        text=True, capture_output=True, check=True)
                self.assertEqual(json.loads(result.stdout),
                                 {'mcp': {'timeout': {'startup': 90000},
                                          'servers': {'orm-lens': {'type': 'local'},
                                                      'playwright': {'type': 'local'}}},
                                  'other': {'setting': True}})
        self.assertEqual(count, 5)
        profile = json.loads((ROOT / 'docker/runner/profile/opencode-system.json.example').read_text())
        denied = {rule['resource'] for rule in profile['policies']
                  if rule['action'] == 'mcp.use' and rule['effect'] == 'deny'}
        self.assertTrue({'context7', 'mui-mcp', 'github', 'postgres'} <= denied)

    def test_sonar_mcp_overrides_the_repo_project_layer_entry(self):
        # The mrmap checkout tracks an opencode.json whose sonarqube entry
        # reads {file:~/.config/opencode/sonar-token}. On runners that file
        # does not exist and OpenCode substitutes an empty string, so the
        # project layer (which outranks OPENCODE_CONFIG) sent an empty
        # Bearer and the server died with HTTP 400 while the gated job-layer
        # injection was silently shadowed (coverage-gate repairs, 31.12.).
        # The gate must therefore also write the gitignored repo .opencode
        # layer, which overrides every discovered direct config.
        text = (ROOT / '.github/workflows/task.yml').read_text()
        entry_lines = [line for line in text.splitlines()
                       if line.strip().startswith("sonar_entry='")]
        self.assertEqual(len(entry_lines), 2)  # work job and repair job
        entry = entry_lines[0].split("='", 1)[1].rsplit("'", 1)[0]
        self.assertIn('/etc/opencode/sonar-token', entry)
        self.assertIn('"SONARQUBE_READ_ONLY": "true"', entry)
        self.assertNotIn('~/.config', entry)
        self.assertEqual(text.count('mkdir -p "$work/repo/.opencode"'), 2)
        self.assertEqual(text.count('.mcp.servers.sonarqube = $sonar'), 4)
        fixture = {'mcp': {'servers': {
            'sonarqube': {'type': 'remote', 'url': 'https://api.sonarcloud.io/mcp',
                          'headers': {'Authorization':
                                      'Bearer {file:~/.config/opencode/sonar-token}'}},
            'github': {'type': 'local'}, 'postgres': {'type': 'local'}}}}
        result = subprocess.run(['jq', '--argjson', 'sonar', entry,
                                 '.mcp.servers.sonarqube = $sonar'],
                                input=json.dumps(fixture), text=True,
                                capture_output=True, check=True)
        effective = json.loads(result.stdout)['mcp']['servers']['sonarqube']
        self.assertEqual(effective['headers']['Authorization'],
                         'Bearer {file:/etc/opencode/sonar-token}')
        self.assertEqual(effective['headers']['SONARQUBE_READ_ONLY'], 'true')

    def test_delegated_jobs_have_no_app_environment_or_token_and_no_plain_prompt(self):
        text = (ROOT / '.github/workflows/task.yml').read_text()
        self.assertNotIn('PROMPT_JSON', text)
        data = yaml.safe_load(text)
        for name in ('work', 'repair'):
            job = data['jobs'][name]
            self.assertNotIn('environment', job)
            self.assertEqual(job['permissions'], {})
            self.assertEqual(job['runs-on']['group'], 'mrmap-production')
            self.assertNotIn('create-github-app-token', json.dumps(job))
            self.assertIn('/opt/mrmap-security/publication.py scan', json.dumps(job))
        for name in ('preflight', 'recheck'):
            self.assertEqual(data['jobs'][name]['runs-on'], 'ubuntu-latest')
            self.assertNotIn('environment', data['jobs'][name])

    def test_native_gettext_runtime_guard_precedes_delegated_execution(self):
        data = yaml.safe_load((ROOT / '.github/workflows/task.yml').read_text())
        for job, scope, model in (('work', 'prepare', 'opencode'),
                                  ('repair', 'refresh', 'repair-phase')):
            steps = data['jobs'][job]['steps']
            guard = next(s for s in steps if s.get('name') == 'Check native gettext runtime')
            self.assertLess(steps.index(guard), next(i for i, s in enumerate(steps)
                                                    if s.get('id') == model))
            self.assertEqual(guard['if'], f"fromJSON(needs.{scope}.outputs.task).kind == 'conflict' && "
                             f"fromJSON(needs.{scope}.outputs.task).gettext_merge == true")
            script = guard['run']
            for name in ('publication.py', 'publication.toml'):
                self.assertIn(f'cmp -s /opt/mrmap-security/{name} '
                              f'"$GITHUB_WORKSPACE/controller/docker/runner/{name}"', script)
            self.assertIn('test -x /usr/bin/msgfmt', script)
            self.assertIn('/usr/bin/msgfmt --version >/dev/null 2>&1', script)
            self.assertIn('runpy.run_path("/opt/mrmap-security/publication.py")', script)
            self.assertIn('Path("/opt/mrmap-security/gitleaks")', script)
            self.assertEqual(script.count('exit 1'), 3)
            self.assertNotIn('continue-on-error', guard)

    def test_native_gettext_runtime_guard_fails_closed_on_old_runner(self):
        data = yaml.safe_load((ROOT / '.github/workflows/task.yml').read_text())
        guard = next(s['run'] for s in data['jobs']['work']['steps']
                     if s.get('name') == 'Check native gettext runtime')
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            installed = workspace / 'installed'
            trusted = workspace / 'controller/docker/runner'
            installed.mkdir()
            trusted.mkdir(parents=True)
            policy = {
                'publication.py': 'def scanner(path):\n    assert path.read_text() == "trusted scanner"\n',
                'publication.toml': 'trusted policy',
            }
            for name, value in policy.items():
                (installed / name).write_text(value)
                (trusted / name).write_text(value)
            scanner = installed / 'gitleaks'
            scanner.write_text('trusted scanner')
            compiler = workspace / 'msgfmt'
            compiler.write_text('#!/bin/sh\nexit 0\n')
            compiler.chmod(0o755)
            script = guard.replace('/opt/mrmap-security/', str(installed) + '/')
            script = script.replace('/usr/bin/msgfmt', str(compiler))
            def execute():
                return subprocess.run(['bash', '-c', script],
                                      env={**os.environ, 'GITHUB_WORKSPACE': tmp},
                                      capture_output=True, text=True)
            self.assertEqual(execute().returncode, 0)
            for name in ('publication.py', 'publication.toml'):
                with self.subTest(name=name):
                    (installed / name).write_text('old policy')
                    result = execute()
                    self.assertEqual(result.returncode, 1)
                    self.assertIn('installed scanner code or rules differ', result.stdout)
                    (installed / name).write_text(policy[name])
            scanner.write_text('tampered scanner')
            result = execute()
            self.assertEqual(result.returncode, 1)
            self.assertIn('pinned scanner executable missing or invalid', result.stdout)
            scanner.write_text('trusted scanner')
            compiler.unlink()
            result = execute()
            self.assertEqual(result.returncode, 1)
            self.assertIn('trusted msgfmt unavailable', result.stdout)

    def test_hostile_stdout_stderr_and_commands_are_quarantined(self):
        data = yaml.safe_load((ROOT / '.github/workflows/task.yml').read_text())
        script = next(s['run'] for s in data['jobs']['work']['steps'] if 'phase_log=' in s.get('run', ''))
        prefix = script.split('          (', 1)[0] if '          (' in script else script.split('\n(\n', 1)[0]
        # YAML strips indentation; execute the actual wrapper with hostile child data.
        prefix, rest = script.split('\n(\n', 1)
        tail = rest.split(') > "$phase_log"', 1)[1]
        with tempfile.TemporaryDirectory() as tmp:
            attack = 'printf "private-value\\n::error::injected\\n"; printf "private-stderr\\n" >&2; exit 7'
            wrapped = prefix + '\n(\n' + attack + '\n) > "$phase_log"' + tail
            result = subprocess.run(['bash', '-euo', 'pipefail', '-c', wrapped],
                                    env={**os.environ, 'RUNNER_TEMP': tmp}, text=True, capture_output=True)
            self.assertEqual(result.returncode, 7)
            self.assertRegex(result.stdout, r'^Phase work-[0-9]+: exit=7 elapsed=[0-9]+s\n$')
            self.assertEqual(result.stderr, '')
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_review_failure_reason_is_fixed_and_private_output_stays_quarantined(self):
        data = yaml.safe_load((ROOT / '.github/workflows/review.yml').read_text())
        script = next(s['run'] for s in data['jobs']['work']['steps'] if 'phase_log=' in s.get('run', ''))
        prefix, rest = script.split('\n(\n', 1)
        tail = rest.split(') > "$phase_log"', 1)[1]
        for code, reason in [(70, 'model exited unsuccessfully'), (73, 'result file missing or empty'),
                             (75, 'result is not a JSON object')]:
            with tempfile.TemporaryDirectory() as tmp:
                attack = f'echo "::error::private-data"; echo private-stderr >&2; exit {code}'
                wrapped = prefix + '\n(\n' + attack + '\n) > "$phase_log"' + tail
                result = subprocess.run(['bash', '-euo', 'pipefail', '-c', wrapped],
                                        env={**os.environ, 'RUNNER_TEMP': tmp}, text=True, capture_output=True)
                self.assertEqual(result.returncode, code)
                self.assertIn(reason, result.stdout)
                self.assertNotIn('private', result.stdout)
                self.assertEqual(result.stderr, '')
                self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_memory_gate_reports_only_a_fixed_marker(self):
        # The gate runs inside the quarantined phase log, so its own decision
        # line can never be published. The workflows must therefore echo only
        # one of the two fixed sentences derived from the state marker file;
        # echoing the file content (or any gate output) verbatim is forbidden.
        fixed = ('echo "memory_gate: read-only memory MCP enabled for this job"',
                 'echo "memory_gate: read-only memory MCP disabled for this job"')
        for filename, markers in (('task.yml', ('Phase work-1', 'Phase repair-5')),
                                  ('review.yml', ('Phase review-1',)),
                                  ('preflight.yml', ('Phase repair-4',))):
            text = (ROOT / '.github/workflows' / filename).read_text()
            for marker in markers:
                with self.subTest(workflow=filename, phase=marker):
                    block = text.split(marker)[1][:1500]
                    self.assertIn(fixed[0], block)
                    self.assertIn(fixed[1], block)
                    self.assertIn('"$RUNNER_TEMP/memory-gate.state"', block)
            self.assertNotIn('echo "$(cat "$RUNNER_TEMP/memory-gate.state"', text)
            self.assertNotIn("echo $(cat \"$RUNNER_TEMP/memory-gate.state\"", text)

    def test_self_hosted_artifact_uploads_retry_the_transient_failure(self):
        # The self-hosted work/repair jobs run untrusted model code (permissions: {},
        # no actions/checkout), so they cannot use a repo-local composite action.
        # The pinned actions/upload-artifact step is therefore retried inline against
        # the transient "Failed to FinalizeArtifact: ECONNRESET" seen on the fleet.
        # A genuine failure (e.g. a missing payload) must still fail the job: exactly
        # one final attempt without continue-on-error, gated on the previous failure,
        # and every attempt overwrites so a partial upload cannot block the retry.
        prefix = 'actions/upload-artifact@'
        critical = {'review.yml': ['work'], 'task.yml': ['work', 'repair']}
        for filename, job_names in critical.items():
            data = yaml.safe_load((ROOT / '.github/workflows' / filename).read_text())
            for job_name in job_names:
                with self.subTest(workflow=filename, job=job_name):
                    steps = data['jobs'][job_name]['steps']
                    retried = [s for s in steps
                               if str(s.get('uses', '')).startswith(prefix)
                               and (s.get('continue-on-error') or 'outcome' in str(s.get('if', '')))]
                    self.assertEqual(len(retried), 3,
                                     'expected two guarded retries plus one final attempt')
                    finals = [s for s in retried if not s.get('continue-on-error')]
                    self.assertEqual(len(finals), 1, 'exactly one unguarded final attempt')
                    self.assertIn('outcome', str(finals[0].get('if', '')),
                                  'final attempt must gate on the previous attempt failing')
                    for step in retried:
                        self.assertTrue(step['with'].get('overwrite'),
                                        'every attempt must overwrite to replace a partial upload')


class RecoverySecurity(unittest.TestCase):
    def source(self):
        return {'repository': {'full_name': 'mrmap-community/mrmap-agent'},
                'head_repository': {'full_name': 'mrmap-community/mrmap-agent'},
                'head_branch': 'main', 'path': '.github/workflows/task.yml',
                'event': 'workflow_dispatch', 'status': 'completed', 'run_attempt': 1}

    def test_forks_pull_requests_other_workflows_and_live_runs_rejected(self):
        for changes in ({'head_repository': {'full_name': 'external/fork'}},
                        {'head_branch': 'feature'}, {'event': 'pull_request'},
                        {'path': '.github/workflows/smoke.yml'}, {'status': 'in_progress'}):
            with patch.dict(os.environ, {'CONTROLLER_TOKEN': 'test'}), patch.object(agent, 'api', return_value={**self.source(), **changes}):
                with self.assertRaises(ValueError):
                    agent.validate_recovery_source('123', '1', 7)

    def test_artifact_missing_expired_or_from_another_run_rejected(self):
        valid = {'name': 'patch-123-1-7', 'expired': False, 'workflow_run': {'id': 123}}
        for artifacts in ([], [dict(valid, expired=True)], [dict(valid, workflow_run={'id': 124})], [valid, valid]):
            with patch.dict(os.environ, {'CONTROLLER_TOKEN': 'test'}), patch.object(agent, 'api', side_effect=[self.source(), {'artifacts': artifacts}]):
                with self.assertRaises(ValueError):
                    agent.validate_recovery_source('123', '1', 7)

    def test_exact_recovery_source(self):
        artifact = {'name': 'patch-123-1-7', 'expired': False, 'workflow_run': {'id': 123}}
        with patch.dict(os.environ, {'CONTROLLER_TOKEN': 'test'}), patch.object(agent, 'api', side_effect=[self.source(), {'artifacts': [artifact]}]):
            agent.validate_recovery_source('123', '1', 7)

    def test_shell_metacharacters_rejected_before_api(self):
        with patch.object(agent, 'api') as api:
            for value in ('0', '-1', '123;id', '../123', '123\n1'):
                with self.assertRaises(ValueError):
                    agent.validate_recovery_source(value, '1', 7)
            api.assert_not_called()
