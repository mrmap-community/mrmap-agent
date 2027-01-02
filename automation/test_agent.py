import os
import unittest
from unittest.mock import patch
import agent
import review


class SonarDiagnostics(unittest.TestCase):
    def test_reads_diagnostic_records_from_raw_rest_log(self):
        from types import SimpleNamespace
        # Raw Actions log format (gh api .../jobs/<id>/logs): one timestamped
        # line per entry, no step column, UTF-8 BOM and ANSI colours present.
        # The echoed workflow source line contains the marker but never
        # parses as JSON, so it must be skipped, not crash.
        log = (
            '\ufeff2026-12-09T12:00:00Z ##[group]Run python3 - <<\'PYTHON\'\n'
            '2026-12-09T12:00:00Z     print(\'SONAR_DIAGNOSTIC \' + json.dumps({\'kind\': kind, **data}))\u001b[0m\n'
            '2026-12-09T12:00:00Z SONAR_DIAGNOSTIC {"kind":"issue","message":"Use Set"}\u001b[0m\n'
        )
        with patch.object(agent, 'api', return_value={'jobs': [{'name': 'sonarcloud', 'conclusion': 'failure', 'id': 42}]}), patch.object(agent.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout=log)) as run:
            self.assertEqual(agent.sonar_diagnostics(1), '{"kind": "issue", "message": "Use Set"}')
            self.assertIn('repos/mrmap-community/mrmap/actions/jobs/42/logs', run.call_args.args[0])
            self.assertNotIn('view', run.call_args.args[0])

    def test_empty_log_body_is_not_a_silent_success(self):
        # gh run view --job --log returned exit 0 with an empty body in
        # production; the REST path must behave the same way without ever
        # claiming a diagnostic that is not in the bytes.
        from types import SimpleNamespace
        with patch.object(agent, 'api', return_value={'jobs': [{'name': 'sonarcloud', 'conclusion': 'failure', 'id': 42}]}), patch.object(agent.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout='')):
            self.assertEqual(agent.sonar_diagnostics(1), '')

    def test_unavailable_job_api_preserves_repair(self):
        with patch.object(agent, 'api', side_effect=RuntimeError('GitHub API 403')):
            self.assertEqual(agent.sonar_diagnostics(1), '')


class CoverageStallTests(unittest.TestCase):
    @staticmethod
    def records(pn, sha, value):
        import json
        return '\n'.join(map(json.dumps, [
            {'kind': 'gate', 'status': 'ERROR', 'conditions': [
                {'metricKey': 'new_coverage', 'status': 'ERROR',
                 'actualValue': value, 'errorThreshold': '80'}]},
            {'kind': 'scope', 'pr': str(pn), 'expectedHead': sha,
             'note': 'Latest PR findings; verify against current head',
             'total': 0, 'returned': 0}]))

    def test_exact_gate_scope_and_values(self):
        for pn, sha, value in [(2390, '42b70bc0962c63fe67b444922776ef7a6cb2fbc2', '67.9'),
                               (2388, '2b161edb20a91ad27e9e97d91c15d19a1d44ffe3', '75.9')]:
            data = self.records(pn, sha, value)
            fp = agent.coverage_fingerprint(data, pn, sha)
            self.assertIsNotNone(fp)
            self.assertEqual(fp, agent.coverage_fingerprint(
                self.records(pn, 'b' * 40, value), pn, 'b' * 40))
            self.assertNotEqual(fp, agent.coverage_fingerprint(
                self.records(pn, sha, '79.8'), pn, sha))
            for bad in (data.splitlines()[0], data.replace('new_coverage', 'new_violations'),
                        data.replace(sha, 'b' * 40), data.replace('"total": 0', '"total": 1'),
                        data+'\n{"kind":"unavailable"}'):
                self.assertIsNone(agent.coverage_fingerprint(bad, pn, sha))

    def test_previous_run_must_be_only_sonar_failure(self):
        from types import SimpleNamespace
        jobs = [{'name': 'sonarcloud', 'conclusion': 'failure', 'id': 42},
                {'name': 'backend', 'conclusion': 'failure', 'id': 43}]
        with patch.object(agent, 'api', return_value={'jobs': jobs}), \
                patch.object(agent.subprocess, 'run', return_value=SimpleNamespace(
                    returncode=0, stdout='')) as log:
            self.assertEqual(agent.sonar_diagnostics(1, sole_failure=True), '')
            log.assert_not_called()


class NativeCoverageCheckTests(unittest.TestCase):
    def setUp(self):
        self.sha = 'a' * 40
        self.run = {'id': 42, 'head_sha': self.sha, 'run_attempt': 1,
                    'name': 'Quality Assurance', 'event': 'pull_request',
                    'status': 'completed', 'conclusion': 'failure'}
        self.job = {'id': 43, 'run_id': 42, 'run_attempt': 1, 'head_sha': self.sha,
                    'name': 'sonarcloud', 'conclusion': 'failure', 'status': 'completed',
                    'started_at': '2027-01-02T05:45:35Z', 'completed_at': '2027-01-02T05:47:02Z'}
        self.dashboard = 'https://sonarcloud.io/dashboard?id=mrmap-community_mrmap&pullRequest=2390'
        self.summary = ("Failed conditions  \n![](https://sonarsource.github.io/sonarcloud-github-static-resources/v2/common/failed.svg '') "
                        "[67.9% Coverage on New Code](https://sonarcloud.io/component_measures?id=mrmap-community_mrmap&pullRequest=2390&metric=new_coverage&view=list) (required ≥ 80%)  \n  \n"
                        f"[See analysis details on SonarQube Cloud]({self.dashboard})\n\n")
        self.check = {'name': 'SonarCloud Code Analysis', 'head_sha': self.sha,
                      'app': {'id': 12526, 'slug': 'sonarqubecloud'},
                      'details_url': self.dashboard, 'status': 'completed', 'conclusion': 'failure',
                      'started_at': '2027-01-02T05:45:53Z', 'completed_at': '2027-01-02T05:46:52Z',
                      'output': {'title': 'Quality Gate failed', 'summary': self.summary,
                                 'annotations_count': 0, 'text': None}}
        self.jobs = {'total_count': 1, 'jobs': [self.job]}
        self.checks = {'total_count': 1, 'check_runs': [self.check]}

    def fingerprint(self, diagnostic=''):
        with patch.object(agent, 'api', side_effect=[self.jobs, self.checks]):
            return agent.coverage_gate_fingerprint(self.run, 2390, self.sha, diagnostic)

    def test_native_app_check_matches_exact_log_fingerprint(self):
        expected = agent.coverage_fingerprint(CoverageStallTests.records(2390, self.sha, '67.9'), 2390, self.sha)
        self.assertEqual(self.fingerprint(), expected)
        self.assertEqual(self.fingerprint('{"kind":"unavailable"}'), expected)

    def test_spoofed_stale_mixed_or_replayed_checks_fail_closed(self):
        for obj, key, wrong in [
                (self.run, 'run_attempt', 2),
                (self.job, 'head_sha', 'b' * 40),
                (self.check, 'head_sha', 'b' * 40),
                (self.check, 'app', {'id': 15368, 'slug': 'github-actions'}),
                (self.check, 'details_url', self.dashboard.replace('2390', '2388')),
                (self.check, 'started_at', '2027-01-02T05:44:00Z'),
                (self.check['output'], 'summary', self.summary.replace('  \n  \n', '  \nother failure\n')),
                (self.checks, 'total_count', 2)]:
            old = obj[key]
            obj[key] = wrong
            self.assertIsNone(self.fingerprint(), key)
            obj[key] = old

    def test_mixed_qa_failure_or_noncoverage_log_cannot_be_overridden(self):
        self.jobs['jobs'].append({'name': 'unit-tests', 'conclusion': 'failure'})
        self.jobs['total_count'] = 2
        self.assertIsNone(self.fingerprint())
        self.jobs['jobs'].pop()
        self.jobs['total_count'] = 1
        self.assertIsNone(self.fingerprint('{"kind":"gate","conditions":[{"metricKey":"new_violations"}]}'))


class FailedPhaseEvidenceTests(unittest.TestCase):
    def test_extracts_only_the_fixed_record_and_reports_timeout(self):
        log = ('2026-12-31T07:37:10.000Z Phase work-1: exit=124 elapsed=10800s\n'
               '2026-12-31T07:37:11.000Z phase-report[work-1]: secret=redacted\n')
        self.assertEqual(agent.parse_failed_phase(log, 'work'), ('work-1', 124, 10800))
        with patch.object(agent, 'failure_class', return_value='model'), \
                patch.object(agent, 'failed_model_phase', return_value=('work-1', 124, 10800)):
            desc = agent.transient_failure_description({'conclusion': 'failure'})
        self.assertEqual(desc, 'failure, class timeout; phase work-1, exit 124, elapsed 10800s')

    def test_early_failure_is_observed_not_invented(self):
        log = '2026-12-30T22:12:27.000Z Phase repair-5: exit=1 elapsed=2s'
        self.assertEqual(agent.parse_failed_phase(log, 'repair'), ('repair-5', 1, 2))
        with patch.object(agent, 'failure_class', return_value='model'), \
                patch.object(agent, 'failed_model_phase', return_value=('repair-5', 1, 2)):
            self.assertIn('exit 1, elapsed 2s', agent.transient_failure_description({'conclusion': 'failure'}))

    def test_unrelated_or_ambiguous_evidence_is_ignored(self):
        for log in ('phase-report[work-1]: Phase work-1: exit=124 elapsed=10800s',
                    'Phase repair-5: exit=124 elapsed=10800s',
                    'Phase work-1: exit=0 elapsed=5s',
                    'Phase work-1: exit=999 elapsed=5s',
                    'Phase work-1: exit=1 elapsed=5s\nPhase work-1: exit=124 elapsed=10800s'):
            self.assertIsNone(agent.parse_failed_phase(log, 'work'))

    def test_log_lookup_uses_controller_token_and_never_returns_log(self):
        from types import SimpleNamespace
        job = {'id': 42, 'name': 'task / repair', 'status': 'completed', 'conclusion': 'failure'}
        with patch.dict(os.environ, {'CONTROLLER_TOKEN': 'controller-test', 'GH_TOKEN': 'other-test'}), \
                patch.object(agent, 'worker_jobs', return_value=[job]), \
                patch.object(agent.subprocess, 'run', return_value=SimpleNamespace(
                    returncode=0, stdout='Phase repair-5: exit=1 elapsed=2s\nprivate diagnostic')) as call:
            evidence = agent.failed_model_phase({'id': 1})
        self.assertEqual(evidence, ('repair-5', 1, 2))
        self.assertEqual(call.call_args.kwargs['env']['GH_TOKEN'], 'controller-test')
        self.assertEqual(call.call_args.args[0], ['gh', 'api', f'repos/{agent.CONTROLLER}/actions/jobs/42/logs'])


class TaskSelection(unittest.TestCase):
    def setUp(self):
        self.issue = {'state': 'open', 'labels': [{'name': agent.APPROVED}], 'updated_at': 'time', 'title': 'feat: Example', 'body': 'Test'}
        self.blockers, self.children, self.prs, self.commits, self.reviews, self.runs, self.comments = [], [], [], [], [], [], []
        self.posts = []
        self.linked, self.orphan = 0, None
        self.sha = 'a' * 40
        self.base_sha = 'b' * 40

    def api(self, path, *args, **kwargs):
        path = path.split('?')[0]
        if args:
            self.posts.append((path, args[0]))
        if path == 'issues/7': return self.issue
        if path == 'issues/7/events': return [{'event': 'labeled', 'label': {'name': agent.APPROVED}, 'actor': {'login': 'maintainer'}}]
        if path == 'collaborators/maintainer/permission': return {'permission': 'write'}
        if path.endswith('/blocked_by'): return self.blockers
        if path.endswith('/sub_issues'): return self.children
        if path == 'pulls':
            return self.prs
        if path == '/graphql': return {'data': {'repository': {'issue': {'closedByPullRequestsReferences': {'totalCount': self.linked}}}}}
        if path.startswith('branches/agent'): return self.orphan
        if path == 'branches/develop': return {'commit': {'sha': self.base_sha}}
        if path == 'pulls/8': return self.prs[0]
        if path == 'pulls/8/commits': return self.commits
        if path == 'pulls/8/reviews': return self.reviews
        if path == 'actions/runs': return self.runs
        if path == 'issues/7/comments':
            if args:
                self.comments.append({**args[0], 'user': {'login': agent.BOT}})
            return self.comments
        if path == 'issues/7/labels':
            return {'labels': self.issue['labels']}
        raise AssertionError(path)

    def candidate(self, ci=False):
        with patch.object(agent, 'api', side_effect=self.api), patch.object(agent, 'BASE', 'develop'), patch.object(agent, 'REVIEWERS', {'reviewer'}), patch.object(agent, 'CI', ci):
            return agent.candidate(7)

    def own_pr(self):
        self.prs = [{'state': 'open', 'number': 8, 'mergeable': True, 'user': {'login': agent.BOT}, 'head': {'sha': self.sha, 'repo': {'full_name': agent.REPO}}, 'base': {'ref': 'develop'}}]

    def cr(self, rid=15, login='reviewer', state='CHANGES_REQUESTED'):
        return {'id': rid, 'state': state, 'user': {'login': login}, 'submitted_at': f'2026-12-01T10:{rid:02d}:00Z'}

    def test_display_updates_do_not_invalidate_task(self):
        before = self.candidate()
        self.issue['updated_at'] = 'later'
        self.issue['labels'] += [{'name': 'agent: working'}, {'name': 'runner: 04'}]
        self.issue['assignees'] = [{'login': agent.BOT}]
        self.assertEqual(self.candidate(), before)
        self.issue['body'] = 'Human changed requirements'
        self.assertNotEqual(self.candidate(), before)

    def test_human_label_invalidates_task(self):
        before = self.candidate()
        self.issue['labels'].append({'name': 'human decision'})
        self.assertNotEqual(self.candidate(), before)

    def test_new(self):
        self.assertEqual(self.candidate()['kind'], 'new')
        self.assertEqual(self.candidate()['branch'], 'agent/issue-7')

    def test_invalid_new_title_is_rejected_before_fetching_base(self):
        self.issue['title'] = 'mapctx: ambiguous story title'
        self.issue['labels'].append({'name': 'type: story'})
        with patch.object(self, 'api', wraps=self.api) as calls:
            self.assertIsNone(self.candidate())
            self.assertFalse(any(c.args[0] == 'branches/develop' for c in calls.call_args_list))
        self.issue['title'] = 'docs(mapctx): specify authorization'
        self.assertEqual(self.candidate()['kind'], 'new')

    def test_paused(self):
        self.issue['labels'].append({'name': agent.PAUSED})
        self.assertIsNone(self.candidate())

    def test_blocker(self):
        self.blockers = [{'state': 'open'}]
        self.assertIsNone(self.candidate())

    def test_parent(self):
        self.children = [{'number': 9}]
        self.assertIsNone(self.candidate())

    def test_linked_manual_pr(self):
        self.linked = 1
        self.assertIsNone(self.candidate())

    def test_orphan(self):
        self.orphan = {'commit': {'sha': self.sha}}
        self.assertIsNone(self.candidate())

    def test_closed_pr(self):
        self.own_pr()
        self.prs[0]['state'] = 'closed'
        self.assertIsNone(self.candidate())

    def test_review(self):
        self.own_pr()
        self.reviews = [self.cr()]
        self.assertEqual(self.candidate()['reviews'], [15])

    def test_review_handled(self):
        self.own_pr()
        self.reviews = [self.cr()]
        self.commits = [{'commit': {'message': 'Fix\n\nMrMap-Review: 15'}}]
        self.assertIsNone(self.candidate())
        self.reviews.append(self.cr(16))
        self.assertEqual(self.candidate()['reviews'], [16])

    def test_unauthorized(self):
        self.own_pr()
        self.reviews = [self.cr(login='stranger')]
        self.assertIsNone(self.candidate())

    def test_superseded(self):
        self.own_pr()
        self.reviews = [self.cr(), self.cr(16, state='APPROVED')]
        self.assertIsNone(self.candidate())

    def test_conflict_precedes_review_and_ci(self):
        self.own_pr()
        self.prs[0]['mergeable'] = False
        self.reviews = [self.cr()]
        task = self.candidate(ci=True)
        self.assertEqual(task['kind'], 'conflict')
        self.assertEqual(task['base_sha'], self.base_sha)
        self.base_sha = 'c' * 40
        self.assertNotEqual(self.candidate(ci=True), task)
        self.assertEqual(task['reviews'], [])
        self.issue['labels'].append({'name': agent.PAUSED})
        self.assertIsNone(self.candidate(ci=True))

    def test_unknown_mergeability_waits(self):
        self.own_pr()
        self.prs[0]['mergeable'] = None
        self.reviews = [self.cr()]
        with patch.object(agent.time, 'sleep') as sleep:
            self.assertIsNone(self.candidate())
            self.assertEqual(sleep.call_count, 3)

    def test_ci_after_transient_unknown_mergeability(self):
        self.own_pr()
        self.runs = [{'id': 42, 'workflow_id': 3, 'event': 'pull_request',
                      'head_branch': 'agent/issue-7', 'status': 'completed',
                      'conclusion': 'failure'}]
        original_api = self.api
        attempts = []

        def api(path, *args, **kwargs):
            if path == 'pulls/8':
                attempts.append(path)
                return {**self.prs[0], 'mergeable': None if len(attempts) == 1 else True}
            return original_api(path, *args, **kwargs)

        with patch.object(self, 'api', side_effect=api), patch.object(agent.time, 'sleep'):
            self.assertEqual(self.candidate(ci=True)['kind'], 'ci')
        self.assertEqual(len(attempts), 2)

    def test_ci(self):
        self.own_pr()
        self.runs = [{'id': 42, 'workflow_id': 3, 'event': 'pull_request', 'head_branch': 'agent/issue-7', 'status': 'completed', 'conclusion': 'failure'}]
        self.assertIsNone(self.candidate())
        self.assertEqual(self.candidate(ci=True)['kind'], 'ci')
        self.runs[0]['status'] = 'in_progress'
        self.assertIsNone(self.candidate(ci=True))

    def _ci_prompt_with_diagnostic(self, diagnostic):
        from types import SimpleNamespace
        self.ci_failure()
        with patch.object(agent, 'api', side_effect=self.api), patch.object(agent, 'BASE', 'develop'), \
                patch.object(agent, 'REVIEWERS', {'reviewer'}), patch.object(agent, 'CI', True), \
                patch.object(agent, 'sonar_diagnostics', return_value=diagnostic), \
                patch.object(agent.subprocess, 'run', return_value=SimpleNamespace(returncode=1, stdout='')):
            task, prompt = agent.candidate(7, context=True)
        self.assertEqual(task['kind'], 'ci')
        return prompt

    def test_coverage_gate_failure_routes_to_sonar_tools(self):
        gate = ('{"kind": "gate", "status": "ERROR", "conditions": [{"metricKey": "new_coverage",'
                ' "status": "ERROR", "actualValue": "40.0", "errorThreshold": "80"}]}')
        prompt = self._ci_prompt_with_diagnostic(gate)
        self.assertIn('sonarqube', prompt)
        self.assertIn('do not reverse-engineer', prompt)
        self.assertIn('stop before editing', prompt)

    def test_exact_coverage_evidence_is_injected_into_the_prompt(self):
        diagnostic = CoverageStallTests.records(8, self.sha, '67.9')
        with patch('coverage_evidence.collect', return_value='{"head":"exact","files":[]}') as collect:
            prompt = self._ci_prompt_with_diagnostic(diagnostic)
        self.assertIn('Measured exact-head backend Cobertura coverage', prompt)
        self.assertIn('NOT Sonar new-code attribution', prompt)
        self.assertIn('{"head":"exact","files":[]}', prompt)
        collect.assert_called_once()
        self.assertEqual(collect.call_args.args[1:], (42, 8, self.sha))

    def test_non_coverage_diagnostic_stays_unrouted(self):
        # A rule-violation gate record must not claim the coverage drill-down
        # hint: the model would chase uncovered lines that are not the blocker.
        gate = ('{"kind": "gate", "status": "ERROR", "conditions": [{"metricKey": "new_violations",'
                ' "status": "ERROR", "actualValue": "2", "errorThreshold": "0"}]}')
        prompt = self._ci_prompt_with_diagnostic(gate)
        self.assertIn('SonarCloud diagnostics', prompt)
        self.assertNotIn('do not reverse-engineer', prompt)

    def ci_failure(self):
        self.own_pr()
        self.runs = [{'id': 42, 'workflow_id': 3, 'event': 'pull_request', 'head_branch': 'agent/issue-7',
                      'status': 'completed', 'conclusion': 'failure', 'name': 'Quality Assurance',
                      'html_url': 'https://github.com/mrmap-community/mrmap/actions/runs/42'}]

    def repair_commits(self, count):
        # Distinct non-head shas keep the repairs out of the head-marker check.
        self.commits = [{'commit': {'message': 'fix: repair\n\nMrMap-CI: ' + x * 40}} for x in 'bcdef'[:count]]

    def coverage_stall(self):
        self.ci_failure()
        prior = 'b' * 40
        self.commits = [{'sha': self.sha, 'parents': [{'sha': prior}],
                         'commit': {'message': 'fix: repair\n\nMrMap-CI: ' + prior}}]
        self.runs[0]['head_sha'] = self.sha
        previous = [{**self.runs[0], 'id': 41, 'head_sha': prior}]
        normal = self.api
        def historical(path, *args, **kwargs):
            if path.startswith('actions/runs?') and 'head_sha=' + prior in path:
                return previous
            return normal(path, *args, **kwargs)
        return prior, historical, previous

    def test_unchanged_coverage_requests_diagnosis_before_cap_and_holds(self):
        prior, historical, _ = self.coverage_stall()
        def diagnostic(run, **kwargs):
            return CoverageStallTests.records(8, self.sha if run == 42 else prior, '67.9')
        with patch.object(self, 'api', side_effect=historical), \
                patch.object(agent, 'sonar_diagnostics', side_effect=diagnostic):
            self.assertIsNone(self.candidate(ci=True))
        self.assertIn('coverage-only Sonar gate fingerprint is unchanged', self.comments[0]['body'])
        self.assertIn('mrmap-diagnosis-request', self.comments[0]['body'])
        with patch.object(agent, 'sonar_diagnostics', return_value='') as logs:
            self.assertIsNone(self.candidate(ci=True))
            logs.assert_not_called()
        self.assertEqual(len(self.comments), 1)
        plan = '<!-- mrmap-diagnosis 8 ' + self.sha + ' ' + 'e' * 64 + ' -->\nplan'
        self.comments[0].update(id=42, created_at='2027-01-02T05:54:11Z')
        diagnosis = {'body': plan, 'created_at': '2027-01-02T05:58:11Z'}
        with patch.object(review, 'diagnosis_plan_comment', return_value=diagnosis), \
                patch.object(agent, 'authorized_approval', side_effect=lambda n, after=None: after is None):
            self.assertIsNone(self.candidate(ci=True))
        with patch.object(review, 'diagnosis_plan_comment', return_value=diagnosis), \
                patch.object(agent, 'authorized_approval', return_value=True) as approval:
            task = self.candidate(ci=True)
            self.assertEqual(task['diagnosis'], agent.hashlib.sha256(plan.encode()).hexdigest())
            self.assertEqual(task['ci_recovery'], 42)
            self.assertEqual(self.candidate(ci=True), task)
            approval.assert_any_call(7, after=diagnosis['created_at'])

    def test_exhausted_unchanged_coverage_does_not_dispatch_on_diagnosis_alone(self):
        prior, historical, _ = self.coverage_stall()
        def diagnostic(run, **kwargs):
            return CoverageStallTests.records(8, self.sha if run == 42 else prior, '67.9')
        diagnosis = {'body': '<!-- mrmap-diagnosis 8 ' + self.sha + ' ' + 'e' * 64 + ' -->\nplan',
                     'created_at': '2027-01-02T05:58:11Z'}
        with patch.object(self, 'api', side_effect=historical), \
                patch.object(agent, 'CI_BUDGET', 1), \
                patch.object(agent, 'sonar_diagnostics', side_effect=diagnostic), \
                patch.object(review, 'diagnosis_plan_comment', return_value=diagnosis), \
                patch.object(agent, 'authorized_approval', side_effect=lambda n, after=None: after is None):
            self.assertIsNone(self.candidate(ci=True))
        # A stale or incomplete native diagnosis is not authorization either.
        with patch.object(self, 'api', side_effect=historical), \
                patch.object(agent, 'CI_BUDGET', 1), \
                patch.object(agent, 'sonar_diagnostics', side_effect=diagnostic), \
                patch.object(review, 'diagnosis_plan_comment', return_value={'body': diagnosis['body']}):
            self.assertIsNone(self.candidate(ci=True))

    def test_new_or_unverified_coverage_failure_keeps_normal_repair(self):
        prior, historical, previous = self.coverage_stall()
        def diagnostic(run, **kwargs):
            return CoverageStallTests.records(8, self.sha if run == 42 else prior,
                                              '75.9' if run == 42 else '67.9')
        with patch.object(self, 'api', side_effect=historical), \
                patch.object(agent, 'sonar_diagnostics', side_effect=diagnostic):
            self.assertEqual(self.candidate(ci=True)['kind'], 'ci')
        previous[0]['status'] = 'in_progress'
        with patch.object(self, 'api', side_effect=historical), \
                patch.object(agent, 'sonar_diagnostics', side_effect=diagnostic):
            self.assertEqual(self.candidate(ci=True)['kind'], 'ci')
        self.assertEqual(self.comments, [])

    def test_old_hold_does_not_suspend_new_head_or_human_pause(self):
        prior, historical, _ = self.coverage_stall()
        self.comments = [{'user': {'login': agent.BOT},
                          'body': '<!-- mrmap-ci-escalation ' + prior + ' -->'}]
        with patch.object(agent, 'sonar_diagnostics', return_value=''):
            self.assertEqual(self.candidate(ci=True)['kind'], 'ci')
        self.issue['labels'].append({'name': agent.PAUSED})
        self.assertIsNone(self.candidate(ci=True))

    def test_ci_cap(self):
        self.ci_failure()
        self.repair_commits(3)
        with patch.object(agent, 'CI_BUDGET', 3):
            self.assertIsNone(self.candidate(ci=True))
        self.assertEqual(len(self.comments), 1)
        self.assertIn('mrmap-ci-escalation', self.comments[0]['body'])
        self.assertIn('runs/42', self.comments[0]['body'])

    def test_ci_cap_escalation_is_deduplicated(self):
        self.ci_failure()
        self.repair_commits(3)
        with patch.object(agent, 'CI_BUDGET', 3):
            self.assertIsNone(self.candidate(ci=True))
            self.assertIsNone(self.candidate(ci=True))
        self.assertEqual(len(self.comments), 1)

    def test_ci_budget_counts_current_episode_only(self):
        # A real commit after earlier repairs restarts the budget.
        self.ci_failure()
        self.commits = ([{'commit': {'message': 'feat: change\n\nCloses #7'}}]
                        + [{'commit': {'message': 'fix: repair\n\nMrMap-CI: ' + x * 40}} for x in 'bcdef'[:2]])
        with patch.object(agent, 'CI_BUDGET', 3):
            self.assertEqual(self.candidate(ci=True)['kind'], 'ci')

    def test_ci_cap_reopens_once_with_a_published_diagnosis_plan(self):
        # #71: a published diagnosis for the exact head replaces silent
        # escalation with one further bounded repair; without it the human gate stays closed.
        self.ci_failure()
        self.repair_commits(3)
        plan = '<!-- mrmap-diagnosis 8 ' + 'a' * 40 + ' ' + 'e' * 64 + ' -->\nplan'
        with patch.object(agent, 'CI_BUDGET', 3), \
                patch.object(review, 'diagnosis_plan', return_value=plan) as granted:
            task = self.candidate(ci=True)
        self.assertEqual(task['kind'], 'ci')
        self.assertEqual(task['diagnosis'], agent.hashlib.sha256(plan.encode()).hexdigest())
        self.assertNotEqual(agent.candidate_key(task),
                            agent.candidate_key({k: v for k, v in task.items() if k != 'diagnosis'}))
        self.assertEqual(self.comments, [])
        granted.assert_called_once()

    def test_ci_cap_reopens_after_exact_escalation_and_fresh_approval(self):
        self.ci_failure()
        self.repair_commits(3)
        self.comments = [{'id': 42, 'user': {'login': agent.BOT},
                          'body': f'<!-- mrmap-ci-escalation {self.sha} -->\nblocked',
                          'created_at': '2026-12-01T10:00:00Z'}]
        with patch.object(agent, 'CI_BUDGET', 3), \
                patch.object(agent, 'authorized_approval', return_value=True) as approval:
            task = self.candidate(ci=True)
        self.assertEqual(task['kind'], 'ci')
        self.assertEqual(task['ci_recovery'], 42)
        approval.assert_any_call(7, after='2026-12-01T10:00:00Z')

    def test_ci_cap_denies_standing_approval_and_spoofed_or_stale_escalation(self):
        self.ci_failure()
        self.repair_commits(3)
        marker = f'<!-- mrmap-ci-escalation {self.sha} -->'
        for author, body, fresh in [
                (agent.BOT, marker, False),
                ('stranger', marker, True),
                (agent.BOT, '<!-- mrmap-ci-escalation ' + 'b' * 40 + ' -->', True)]:
            self.comments = [{'id': 42, 'user': {'login': author}, 'body': body,
                              'created_at': '2026-12-01T10:00:00Z'}]
            with patch.object(agent, 'CI_BUDGET', 3), \
                    patch.object(agent, 'authorized_approval',
                                 side_effect=lambda n, after=None: after is None or fresh):
                self.assertIsNone(self.candidate(ci=True))

    def test_pause_leaves_a_visible_marker_comment_on_the_issue(self):
        # Production case #1692: the bot paused with `agent: paused` and zero
        # comments. Pauses are now self-documenting and marked as machine-made.
        with patch.object(agent, 'api', side_effect=self.api):
            agent.pause(7, 'Preflight or its single repair failed; no validated patch')
        self.assertEqual(len(self.comments), 1)
        self.assertIn('<!-- mrmap-automated-pause -->', self.comments[0]['body'])
        self.assertIn('Preflight or its single repair failed', self.comments[0]['body'])
        self.assertEqual([path for path, _ in self.posts if path == 'issues/7/labels'],
                         ['issues/7/labels'])

    def adopted_pr(self):
        self.own_pr()
        pr = self.prs[0]
        pr['user']['login'] = 'old-bot'
        pr['head']['ref'] = 'agent/issue-7-v2'
        self.reviews = [self.cr()]
        return pr

    def adopted_candidate(self, ci=False, duplicate=False):
        def api(path, *args, **kwargs):
            if path.startswith('pulls?') and 'issue-7-v2' not in path:
                return self.prs if duplicate else []
            return self.api(path, *args, **kwargs)
        with patch.object(agent, 'ADOPTED_PRS', {7: (8, 'agent/issue-7-v2', 'old-bot')}), patch.object(agent, 'api', side_effect=api), patch.object(agent, 'BASE', 'develop'), patch.object(agent, 'REVIEWERS', {'reviewer'}), patch.object(agent, 'CI', ci):
            return agent.candidate(7)

    def test_adopt_exact_legacy_pr(self):
        self.adopted_pr()
        task = self.adopted_candidate()
        self.assertEqual((task['pr'], task['branch'], task['reviews']),
                         (8, 'agent/issue-7-v2', [15]))

    def test_adopted_identity_must_match(self):
        pr = self.adopted_pr()
        for key, wrong in [('number', 9), ('user', {'login': 'stranger'}),
                           ('head', {'sha': self.sha, 'ref': 'wrong', 'repo': {'full_name': agent.REPO}}),
                           ('head', {'sha': self.sha, 'ref': 'agent/issue-7-v2', 'repo': {'full_name': 'fork/mrmap'}}),
                           ('base', {'ref': 'master'}), ('state', 'closed')]:
            original = pr[key]
            pr[key] = wrong
            self.assertIsNone(self.adopted_candidate(), key)
            pr[key] = original

    def test_adopted_no_duplicate_or_new_pr(self):
        self.adopted_pr()
        self.assertIsNone(self.adopted_candidate(duplicate=True))
        self.prs = []
        self.assertIsNone(self.adopted_candidate())

    def test_adoption_does_not_bypass_approval(self):
        self.adopted_pr()
        self.issue['labels'] = []
        self.assertIsNone(self.adopted_candidate())
        self.issue['labels'] = [{'name': agent.APPROVED}, {'name': agent.PAUSED}]
        self.assertIsNone(self.adopted_candidate())

    def test_other_legacy_author_still_denied(self):
        self.adopted_pr()
        self.assertIsNone(self.candidate())

    def test_adopted_ci_repair_uses_existing_branch(self):
        self.adopted_pr()
        self.reviews = []
        self.runs = [{'id': 42, 'workflow_id': 3, 'event': 'pull_request',
                      'head_branch': 'agent/issue-7-v2', 'status': 'completed', 'conclusion': 'failure'}]
        self.assertEqual(self.adopted_candidate(ci=True)['kind'], 'ci')

    def test_protected(self):
        for path in ['.github/workflows/test.yml', '.opencode/config.json', 'x/opencode.json', '.gitmodules',
                     '.serena/project.yml', 'sub/.serena/memories/x.md']:
            self.assertTrue(agent.forbidden(path))
        self.assertFalse(agent.forbidden('mrmap/tests.py'))

    def test_failed_preflight_pauses_without_pushing(self):
        import os, json
        task = {'issue': 7, 'sha': self.sha}
        with patch.dict(os.environ, {'TASK': json.dumps(task), 'WORK_RESULT': 'preflight_failed'}), patch.object(agent, 'candidate', return_value=task), patch.object(agent, 'pause') as pause, patch.object(agent, 'git') as git:
            agent.publish()
            pause.assert_called_once_with(7, 'Preflight or its single repair failed; no validated patch')
            git.assert_not_called()

    def test_stale(self):
        import os, json
        with patch.dict(os.environ, {'TASK': json.dumps({'issue': 7, 'sha': 'old'})}), patch.object(agent, 'candidate', return_value={'issue': 7, 'sha': 'new'}), patch.object(agent, 'git') as git:
            agent.publish()
            git.assert_not_called()


class RestartSelection(unittest.TestCase):
    def setUp(self):
        self.selection = TaskSelection()
        self.selection.setUp()
        self.selection.issue['title'] = 'docs: document native storage baseline'
        self.old = {'number': 99, 'state': 'closed', 'merged': False,
                    'merged_at': None, 'head': {'ref': 'agent/issue-7',
                                              'repo': {'full_name': agent.REPO}}}
        self.history = [self.old]
        self.link_nodes = [{'number': 99, 'repository': {'nameWithOwner': agent.REPO}}]
        self.more = False
        self.old_branch = None

    def api(self, path, *args, **kwargs):
        from urllib.parse import parse_qs, urlsplit
        if path.startswith('pulls?'):
            head = parse_qs(urlsplit(path).query)['head'][0]
            if head == agent.OWNER + ':agent/issue-7':
                return self.history
            self.assertEqual(head, agent.OWNER + ':agent/issue-7-v2')
            return self.selection.prs
        if path == 'pulls/99':
            return self.old
        if path == 'branches/agent%2Fissue-7':
            return self.old_branch
        if path == '/graphql':
            return {'data': {'repository': {'issue': {'closedByPullRequestsReferences': {
                'totalCount': len(self.link_nodes), 'pageInfo': {'hasNextPage': self.more},
                'nodes': self.link_nodes}}}}}
        return self.selection.api(path, *args, **kwargs)

    def candidate(self, context=False):
        with patch.object(agent, 'RESTART_APPROVALS', {7: ('agent/issue-7-v2', (99,))}), \
                patch.object(agent, 'api', side_effect=self.api), \
                patch.object(agent, 'BASE', 'develop'), patch.object(agent, 'REVIEWERS', {'reviewer'}):
            return agent.candidate(7, context=context)

    def test_exact_rejected_pr_allows_fresh_branch_at_current_base(self):
        task, prompt = self.candidate(context=True)
        self.assertEqual((task['kind'], task['branch'], task['sha']),
                         ('new', 'agent/issue-7-v2', self.selection.base_sha))
        self.assertIn('Rejected PR(s): #99', prompt)
        self.assertIn('Do not reopen, cherry-pick or continue', prompt)

    def test_prompt_names_grounded_docs_and_orm_lens_tools_exactly(self):
        # Adoption lesson: MCP tools are only used when the prompt names them
        # with their real names and signatures (serena pattern); a hallucinated
        # name (get_page, orm-lens__read_file) costs the session its fallback.
        task, prompt = self.candidate(context=True)
        self.assertIn('before websearch, webfetch, pip download', prompt)
        self.assertIn('tools.grounded_docs.list_pages', prompt)
        self.assertNotIn('get_page', prompt)
        self.assertIn('tools["orm-lens"].nplusone_scan({})', prompt)
        self.assertIn("find_relations({model: 'app_label.ModelName'})", prompt)
        self.assertIn('sql_guard or assertNumQueries', prompt)
        self.assertIn('Any other orm-lens name does not exist', prompt)

    def test_missing_or_additional_legacy_history_denied(self):
        for history in ([], [self.old, {**self.old, 'number': 100}]):
            self.history = history
            self.assertIsNone(self.candidate())

    def test_reopened_or_merged_or_unverifiable_old_pr_denied(self):
        for fields in ({'state': 'open'}, {'merged': True}, {'merged': None},
                       {'merged_at': '2026-12-01'}, {'head': {'ref': 'wrong', 'repo': {'full_name': agent.REPO}}},
                       {'head': {'ref': 'agent/issue-7', 'repo': {'full_name': 'fork/mrmap'}}}):
            with self.subTest(fields=fields), patch.dict(self.old, fields):
                self.assertIsNone(self.candidate())

    def test_unrelated_or_incomplete_link_history_denied(self):
        for node in ({'number': 100, 'repository': {'nameWithOwner': agent.REPO}},
                     {'number': 99, 'repository': {'nameWithOwner': 'fork/mrmap'}}):
            self.link_nodes.append(node)
            self.assertIsNone(self.candidate())
            self.link_nodes.pop()
        self.more = True
        self.assertIsNone(self.candidate())

    def test_recreated_old_or_orphaned_new_branch_denied(self):
        self.old_branch = {'commit': {'sha': self.selection.sha}}
        self.assertIsNone(self.candidate())
        self.old_branch = None
        self.selection.orphan = {'commit': {'sha': self.selection.sha}}
        self.assertIsNone(self.candidate())

    def test_normal_approval_and_dependency_gates_remain(self):
        self.selection.issue['labels'].append({'name': agent.PAUSED})
        self.assertIsNone(self.candidate())
        self.selection.issue['labels'].pop()
        self.selection.blockers = [{'state': 'open'}]
        self.assertIsNone(self.candidate())

    def test_new_generation_review_is_normal_and_closed_generation_not_reused(self):
        self.selection.own_pr()
        pr = self.selection.prs[0]
        pr['head']['ref'] = 'agent/issue-7-v2'
        self.selection.reviews = [self.selection.cr()]
        self.link_nodes.append({'number': 8, 'repository': {'nameWithOwner': agent.REPO}})
        self.assertEqual(self.candidate()['reviews'], [15])
        pr['state'] = 'closed'
        self.assertIsNone(self.candidate())

    def test_untrusted_replacement_pr_cannot_be_adopted(self):
        self.selection.own_pr()
        self.selection.prs[0]['user']['login'] = 'stranger'
        self.selection.reviews = [self.selection.cr()]
        self.assertIsNone(self.candidate())

    def test_no_restart_approval_means_original_guard(self):
        self.selection.prs = [self.old]
        self.assertIsNone(self.selection.candidate())


class PullRequestTitle(unittest.TestCase):
    def issue(self, title, *types):
        return {'title': title, 'labels': [{'name': label} for label in types]}

    def test_preserves_class_scope_and_breaking_marker(self):
        for title in (
            'fix(release): defer planning until the current version is published and synchronized',
            'feat(api)!: remove a legacy endpoint',
            'perf: reduce queries',
            'build(deps): update dependency',
            'docs: document installation',
        ):
            with self.subTest(title=title):
                self.assertEqual(agent.pr_title(self.issue(title, 'type: bug')), title)

    def test_uses_explicit_issue_type_for_unclassified_titles(self):
        for label, kind in (
            ('type: bug', 'fix'), ('type: feature', 'feat'),
            ('type: documentation', 'docs'), ('type: housekeeping', 'chore'),
        ):
            with self.subTest(label=label):
                self.assertEqual(agent.pr_title(self.issue('Improve the release process', label)),
                                 f'{kind}: Improve the release process')

    def test_refuses_ambiguous_or_malformed_titles(self):
        for issue in (
            self.issue('Example'),
            self.issue('Example', 'type: bug', 'type: feature'),
            self.issue('Example', 'type: story'),
            self.issue('Example', 'type: bug', 'type: deprecation'),
            self.issue('fix:missing space', 'type: bug'),
            self.issue('FIX: uppercase', 'type: bug'),
            self.issue('unknown!: breaking change', 'type: bug'),
            self.issue('fix: ', 'type: bug'),
            self.issue('fix: first\nsecond'),
            self.issue('fix: ' + 'x' * 240),
        ):
            with self.subTest(issue=issue):
                with self.assertRaises(ValueError):
                    agent.pr_title(issue)

    def test_invalid_title_pauses_before_any_branch_push(self):
        import json
        import os
        issue = {'state': 'open', **self.issue('Unclassified', agent.APPROVED)}
        task = {'issue': 7, 'kind': 'new', 'issue_updated': agent.issue_revision(issue)}
        with patch.dict(os.environ, {'TASK': json.dumps(task), 'WORK_RESULT': 'success'}), \
                patch.object(agent, 'candidate', return_value=task), \
                patch.object(agent, 'api', return_value=issue), \
                patch.object(agent, 'pause') as pause, patch.object(agent, 'git') as git:
            agent.publish()
            pause.assert_called_once()
            git.assert_not_called()

    def test_publication_uses_title_and_keeps_issue_link_in_body(self):
        import json
        import os
        import tempfile
        from pathlib import Path
        title = 'fix(release): defer planning'
        issue = {'state': 'open', **self.issue(title, agent.APPROVED)}
        task = {'issue': 7, 'kind': 'new', 'issue_updated': agent.issue_revision(issue),
                'branch': 'agent/issue-7', 'base': 'develop', 'sha': 'a' * 40, 'reviews': []}
        with tempfile.TemporaryDirectory() as work:
            patch_file = Path(work) / 'candidate.patch'
            patch_file.write_text('test patch')
            with patch.dict(os.environ, {'TASK': json.dumps(task), 'WORK_RESULT': 'success',
                                        'PATCH': str(patch_file), 'VALIDATED_TREE': 'b' * 40}), \
                    patch.object(agent, 'candidate', return_value=task), \
                    patch.object(agent, 'scan_for_publication'), \
                    patch.object(agent, 'api', side_effect=[issue, {'html_url': 'https://example.test/pr'}]) as api, \
                    patch.object(agent, 'git', side_effect=lambda *args, **kwargs: (b'b' * 40 + b'\n' if args[0] == 'write-tree' else b'backend/example.py\0')):
                agent.publish()
            path, data = api.call_args.args
            self.assertEqual(path, 'pulls')
            self.assertEqual(data['title'], title)
            self.assertTrue(data['body'].startswith('Closes #7\n'))


class VulnerabilityPullRequestBody(unittest.TestCase):
    def umbrella(self, **overrides):
        return {'title': 'security: redis: patch packages',
                'body': 'Konsolidiert 2 Einzel-Issues\n\nCloses #8\nCloses #9\n',
                'author_association': 'MEMBER', 'user': {'login': 'maintainer'},
                **overrides}

    def ledger_api(self, path, **kwargs):
        if '/comments?' in path:
            return [{'author_association': 'MEMBER', 'user': {'login': 'maintainer'},
                     'body': 'Konsolidiert in #7 — wird mit dem Merge geschlossen.'}]
        number = int(path.split('/')[1])
        return {'number': number, 'body': '<!-- vuln-triage:1 key=C:image:pkg -->'}

    def test_verified_cve_references_are_non_closing(self):
        with patch.object(agent, 'api', side_effect=self.ledger_api):
            body = agent.pr_body(self.umbrella(), 7)
        self.assertIn('Consolidated vulnerability ledger issues: #8, #9.', body)
        self.assertIn('vuln_ledger_cleanup.py', body)
        self.assertEqual([line for line in body.splitlines() if line.startswith('Closes ')],
                         ['Closes #7'])

    def test_ordinary_or_untrusted_issue_does_not_import_closing_keywords(self):
        for issue in ({'title': 'fix: regular', 'body': 'Closes #9'},
                      self.umbrella(author_association='CONTRIBUTOR')):
            with patch.object(agent, 'api') as api:
                self.assertNotIn('#9', agent.pr_body(issue, 7))
                api.assert_not_called()

    def test_missing_reciprocal_confirmation_is_refused(self):
        def api(path, **kwargs):
            if '/comments?' in path:
                return [{'author_association': 'CONTRIBUTOR', 'user': {'login': 'other'},
                         'body': 'Konsolidiert in #7 — forged'}]
            return self.ledger_api(path)
        with patch.object(agent, 'api', side_effect=api), self.assertRaises(ValueError):
            agent.pr_body(self.umbrella(), 7)

    def test_invalid_or_unrelated_reference_is_refused(self):
        for body in ('Konsolidiert 1\nCloses #7\n',
                     'Konsolidiert 1\nCloses other/repo#8\n',
                     'Konsolidiert 1\nCloses #8\nCloses #9\nignored'):
            with patch.object(agent, 'api') as api, self.assertRaises(ValueError):
                agent.pr_body(self.umbrella(body=body), 7)
            api.assert_not_called()
        with patch.object(agent, 'api', return_value={'number': 8, 'body': 'unrelated'}), \
                self.assertRaises(ValueError):
            agent.pr_body(self.umbrella(), 7)


class RefreshTask(unittest.TestCase):
    def setUp(self):
        self.task = {'issue': 7, 'kind': 'new', 'sha': 'a' * 40,
                     'base': 'develop', 'issue_updated': 'original'}
        self.current = {**self.task, 'sha': 'b' * 40}

    def test_fast_forward(self):
        with patch.object(agent, 'candidate', return_value=self.current), patch.object(agent, 'api', return_value={'status': 'ahead'}):
            self.assertEqual(agent.refresh_task(self.task), self.current)

    def test_unchanged(self):
        with patch.object(agent, 'candidate', return_value=self.task), patch.object(agent, 'api') as api:
            self.assertEqual(agent.refresh_task(self.task), self.task)
            api.assert_not_called()

    def test_changed_authorization_or_scope(self):
        for current in (None, {**self.current, 'issue_updated': 'changed'},
                        {**self.current, 'base': 'master'},
                        {**self.current, 'kind': 'review'}):
            with patch.object(agent, 'candidate', return_value=current), patch.object(agent, 'api') as api:
                with self.assertRaises(ValueError):
                    agent.refresh_task(self.task)
                api.assert_not_called()

    def test_diverged_target(self):
        with patch.object(agent, 'candidate', return_value=self.current), patch.object(agent, 'api', return_value={'status': 'diverged'}):
            with self.assertRaises(ValueError):
                agent.refresh_task(self.task)

    def test_existing_pr_head_change(self):
        task = {**self.task, 'kind': 'review'}
        with patch.object(agent, 'candidate', return_value={**task, 'sha': 'b' * 40}):
            with self.assertRaises(ValueError):
                agent.refresh_task(task)


class FailureClassification(unittest.TestCase):
    """#70: transient infrastructure/API/model failures vs deterministic code."""

    def job(self, name, conclusion='failure'):
        return {'name': 'task / ' + name, 'status': 'completed', 'conclusion': conclusion}

    def run(self, conclusion='failure'):
        return {'status': 'completed', 'conclusion': conclusion, 'id': 1}

    def classify(self, *failed, conclusion='failure', jobs=None, **run):
        if jobs is None:
            jobs = [self.job(name) for name in failed] if failed else []
        return agent.classify_failure({**self.run(conclusion), **run}, jobs=jobs)

    def test_infrastructure_stages_are_transient(self):
        for stage in ('prepare', 'refresh', 'preflight', 'publish', 'recovery', 'work', 'repair'):
            with self.subTest(stage=stage):
                self.assertEqual(self.classify(stage), 'transient')

    def test_red_repair_outcome_is_deterministic(self):
        # Repair completed and the recheck still reported red code.
        jobs = [self.job('recheck', 'success'), self.job('preflight_failed')]
        self.assertEqual(self.classify(jobs=jobs), 'deterministic')

    def test_model_death_during_repair_is_transient(self):
        jobs = [self.job('repair'), self.job('preflight_failed')]
        self.assertEqual(self.classify(jobs=jobs), 'transient')

    def test_unrepairable_infrastructure_is_transient(self):
        jobs = [self.job('preflight', 'success'), self.job('preflight_failed'),
                {'name': 'task / repair', 'status': 'completed', 'conclusion': 'skipped'}]
        self.assertEqual(self.classify(jobs=jobs), 'transient')

    def test_recheck_job_death_is_deterministic(self):
        self.assertEqual(self.classify('recheck'), 'deterministic')

    def test_run_level_transient_conclusions(self):
        for conclusion in ('cancelled', 'timed_out', 'action_required'):
            with self.subTest(conclusion=conclusion):
                self.assertEqual(self.classify(conclusion=conclusion), 'transient')

    def test_runner_loss_without_jobs_is_transient(self):
        self.assertEqual(self.classify(), 'transient')

    def test_unclassified_stage_or_missing_evidence_fails_closed(self):
        self.assertEqual(self.classify('mystery'), 'deterministic')
        with patch.object(agent, 'worker_jobs', return_value=None):
            self.assertEqual(agent.classify_failure(self.run()), 'deterministic')

    def test_success_and_active_runs_are_not_failures(self):
        self.assertIsNone(self.classify(conclusion='success'))
        self.assertIsNone(agent.classify_failure({'status': 'in_progress', 'conclusion': None}))


class FailureClassEvidence(unittest.TestCase):
    """#85: timeout/exit-124, runner loss, model and API failures and
    deterministic red code are distinct classes with sanitized evidence."""

    def job(self, name, conclusion='failure', steps=None):
        job = {'name': 'task / ' + name, 'status': 'completed', 'conclusion': conclusion}
        if steps is not None:
            job['steps'] = steps
        return job

    def run(self, conclusion='failure'):
        return {'status': 'completed', 'conclusion': conclusion, 'id': 1}

    def test_exit_124_repair_timeout_is_a_timeout_not_red_code(self):
        # Production replay (repair run 50670276738): the repair job hit its
        # wall-clock limit (exit 124). That is an attempt failure, bounded-
        # retryable, and must never be counted as deterministic red code.
        jobs = [self.job('repair', 'timed_out')]
        self.assertEqual(agent.failure_class(self.run(), jobs=jobs), 'timeout')
        self.assertEqual(agent.classify_failure(self.run(), jobs=jobs), 'transient')
        jobs = [self.job('repair', 'failure',
                         steps=[{'name': 'Run repair model', 'conclusion': 'timed_out'}])]
        self.assertEqual(agent.failure_class(self.run(), jobs=jobs), 'timeout')
        self.assertEqual(agent.classify_failure(self.run(), jobs=jobs), 'transient')

    def test_run_level_timeout_and_cancel_are_distinct_classes(self):
        self.assertEqual(agent.failure_class(self.run('timed_out')), 'timeout')
        self.assertEqual(agent.failure_class(self.run('cancelled')), 'runner')
        self.assertEqual(agent.failure_class(self.run('action_required')), 'runner')
        for conclusion in ('timed_out', 'cancelled', 'action_required'):
            self.assertEqual(agent.classify_failure(self.run(conclusion)), 'transient')

    def test_early_nonzero_exit_classes_by_stage(self):
        self.assertEqual(agent.failure_class(self.run(), jobs=[self.job('work')]), 'model')
        self.assertEqual(agent.failure_class(self.run(), jobs=[self.job('prepare')]), 'api')
        self.assertEqual(agent.failure_class(self.run(), jobs=[]), 'runner')
        self.assertEqual(agent.failure_class(self.run(), jobs=[self.job('recheck')]), 'deterministic')
        self.assertEqual(agent.failure_class(self.run(), jobs=[self.job('mystery')]), 'deterministic')
        with patch.object(agent, 'worker_jobs', return_value=None):
            self.assertEqual(agent.failure_class(self.run()), 'deterministic')

    def test_preflight_failed_subclasses_keep_the_old_routing(self):
        red = [self.job('recheck', 'success'), self.job('preflight_failed')]
        self.assertEqual(agent.failure_class(self.run(), jobs=red), 'deterministic')
        died = [self.job('repair'), self.job('preflight_failed')]
        self.assertEqual(agent.failure_class(self.run(), jobs=died), 'model')
        self.assertEqual(agent.classify_failure(self.run(), jobs=died), 'transient')
        unrepairable = [self.job('preflight', 'success'), self.job('preflight_failed'),
                        self.job('repair', 'skipped')]
        self.assertEqual(agent.classify_failure(self.run(), jobs=unrepairable), 'transient')
        infra = [self.job('preflight_failed')]
        self.assertEqual(agent.failure_class(self.run(), jobs=infra), 'api')

    def test_failed_publication_gate_does_not_retry_unchanged_candidate(self):
        for stage, name in (
            ('work', 'Scan publication payload'),
            ('preflight', 'Scan publication payload'),
            ('repair', 'Scan publication payload'),
            ('recheck', 'Scan publication payload'),
            ('publish', 'Rescan candidate before acquiring publishing credentials'),
        ):
            with self.subTest(stage=stage):
                jobs = [self.job(stage, steps=[{'name': name, 'conclusion': 'failure'}])]
                self.assertEqual(agent.failure_class(self.run(), jobs=jobs), 'publication')
                self.assertEqual(agent.classify_failure(self.run(), jobs=jobs), 'deterministic')

    def test_missing_or_unrelated_scan_evidence_is_not_a_publication_finding(self):
        for name, conclusion in (
            ('Scan publication payload', 'success'),
            ('Scan publication payload', 'skipped'),
            ('Scan publication payload (untrusted suffix)', 'failure'),
            ('Upload candidate', 'failure'),
        ):
            with self.subTest(name=name, conclusion=conclusion):
                jobs = [self.job('work', steps=[{'name': name, 'conclusion': conclusion}])]
                self.assertEqual(agent.failure_class(self.run(), jobs=jobs), 'model')

    def test_native_gettext_runtime_mismatch_is_not_retryable_model_failure(self):
        for stage in ('work', 'repair'):
            with self.subTest(stage=stage):
                jobs = [self.job(stage, steps=[{
                    'name': 'Check native gettext runtime', 'conclusion': 'failure'}])]
                self.assertEqual(agent.failure_class(self.run(), jobs=jobs), 'tooling')
                self.assertEqual(agent.classify_failure(self.run(), jobs=jobs), 'deterministic')
                jobs[0]['steps'][0]['conclusion'] = 'success'
                self.assertEqual(agent.failure_class(self.run(), jobs=jobs), 'model')

    def test_explicit_scanner_timeout_remains_bounded_attempt_timeout(self):
        jobs = [self.job('work', steps=[{'name': 'Scan publication payload',
                                        'conclusion': 'timed_out'}])]
        self.assertEqual(agent.failure_class(self.run(), jobs=jobs), 'timeout')

    def test_classification_is_sanitized(self):
        # Only names and conclusions are inspected: a hostile step name or
        # log content smuggled into the job record never reaches evidence.
        hostile = self.job('repair', 'timed_out',
                           steps=[{'name': 'x\n::error::pwn <!-- secret -->',
                                   'conclusion': 'timed_out'}])
        self.assertEqual(agent.failure_class(self.run(), jobs=[hostile]), 'timeout')


class ExactGettextRecovery(unittest.TestCase):
    def setUp(self):
        self.fixture = TaskSelection()
        self.fixture.setUp()
        self.fixture.own_pr()
        self.fixture.prs[0]['mergeable'] = False
        self.approval = {'event': 'labeled', 'label': {'name': agent.APPROVED},
                         'actor': {'login': 'maintainer'}, 'created_at': '2027-01-02T01:00:02Z'}
        self.fixture.comments = [{'id': 42, 'user': {'login': agent.BOT},
                                  'body': '<!-- mrmap-automated-pause -->\nreason',
                                  'created_at': '2027-01-01T22:00:00Z'}]
        self.pin = {'pr': 8, 'sha': self.fixture.sha, 'base_sha': self.fixture.base_sha,
                    'issue_updated': agent.issue_revision(self.fixture.issue),
                    'pause_comment': 42, 'verified_at': '2027-01-02T01:00:00Z'}

    def api(self, path, *args, **kwargs):
        if path.split('?')[0] == 'issues/7/events':
            return [self.approval]
        return self.fixture.api(path, *args, **kwargs)

    def choose(self, registry=True):
        with patch.object(agent, 'GETTEXT_RECOVERIES', {7: self.pin} if registry else {}), \
                patch.object(agent, 'api', side_effect=self.api), \
                patch.object(agent, 'BASE', 'develop'), patch.object(agent, 'REVIEWERS', {'reviewer'}):
            return agent.candidate(7)

    def test_exact_pins_choose_one_stable_strategy_not_a_new_budget(self):
        task = self.choose()
        self.assertTrue(task['gettext_merge'])
        self.assertNotEqual(agent.candidate_key(task), agent.candidate_key(self.choose(False)))
        self.fixture.issue['labels'].append({'name': 'agent: working'})
        self.pin['verified_at'] = '2027-01-02T01:00:01Z'  # same strategy, newer evidence
        self.assertEqual(agent.candidate_key(self.choose()), agent.candidate_key(task))

    def test_fresh_approval_and_authentic_pause_evidence_required(self):
        self.approval['created_at'] = self.pin['verified_at']
        self.assertIsNone(self.choose())
        self.approval['created_at'] = '2027-01-02T01:00:02Z'
        self.fixture.comments[0]['user']['login'] = 'stranger'
        self.assertIsNone(self.choose())
        self.fixture.comments[0]['user']['login'] = agent.BOT
        self.fixture.comments[0]['id'] = 999
        self.assertIsNone(self.choose())

    def test_pause_or_revoked_approval_never_reopened(self):
        self.fixture.issue['labels'].append({'name': agent.PAUSED})
        self.assertIsNone(self.choose())
        self.fixture.issue['labels'].pop()
        self.approval['event'] = 'unlabeled'
        self.assertIsNone(self.choose())

    def test_changed_head_base_or_issue_revision_do_not_fall_back(self):
        self.fixture.prs[0]['head']['sha'] = 'c' * 40
        self.assertIsNone(self.choose())
        self.fixture.prs[0]['head']['sha'] = self.fixture.sha
        self.fixture.base_sha = 'd' * 40
        self.assertIsNone(self.choose())
        self.fixture.base_sha = self.pin['base_sha']
        self.fixture.issue['body'] = 'unrelated requirements'
        self.assertIsNone(self.choose())

    def test_exact_legacy_pause_author_and_ledger_strategy_are_reviewed_pins(self):
        self.pin['pause_author'] = 'mrmap-agent-bot'
        self.pin['release_ledger_keep_target'] = True
        self.assertIsNone(self.choose())  # different author, even the current bot
        self.fixture.comments[0]['user']['login'] = 'mrmap-agent-bot'
        self.fixture.comments[0]['body'] += '\nrelease ledger preservation'
        task = self.choose()
        self.assertTrue(task['gettext_merge'])
        self.assertTrue(task['release_ledger_keep_target'])
        self.assertNotIn('release_ledger_keep_target', self.choose(False))
        self.pin.pop('release_ledger_keep_target')
        self.assertNotIn('release_ledger_keep_target', self.choose())

    def test_unregistered_conflict_cannot_opt_in_from_comments(self):
        self.fixture.comments[0]['body'] += '\ngettext_merge=true'
        self.assertNotIn('gettext_merge', self.choose(False))


class CIStateClassification(TaskSelection):
    """#85: pending CI, missing CI and a confirmed conflict are three
    different states with distinct routing; a conflict never waits for CI."""

    def capture(self, **kwargs):
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            result = self.candidate(**kwargs)
        return result, buf.getvalue()

    def test_missing_ci_is_a_visible_blocker(self):
        self.own_pr()
        result, logged = self.capture(ci=True)
        self.assertIsNone(result)
        self.assertIn('no CI runs observed for the current head', logged)

    def test_pending_ci_waits_silently(self):
        self.own_pr()
        self.runs = [{'id': 42, 'workflow_id': 3, 'event': 'pull_request',
                      'head_branch': 'agent/issue-7', 'status': 'in_progress',
                      'conclusion': None}]
        result, logged = self.capture(ci=True)
        self.assertIsNone(result)
        self.assertNotIn('no CI runs observed', logged)

    def test_conflict_never_waits_for_ci(self):
        # Production case #1694 / PR 2278: a confirmed conflict is not simply
        # pending CI; the controlled repair path must run regardless of runs.
        self.own_pr()
        self.prs[0]['mergeable'] = False
        self.runs = [{'id': 42, 'workflow_id': 3, 'event': 'pull_request',
                      'head_branch': 'agent/issue-7', 'status': 'in_progress',
                      'conclusion': None}]
        task = self.candidate(ci=True)
        self.assertEqual(task['kind'], 'conflict')
        self.assertEqual(task['base_sha'], self.base_sha)

    def test_unknown_mergeability_is_not_a_conflict(self):
        self.own_pr()
        self.prs[0]['mergeable'] = None
        self.runs = []
        with patch.object(agent.time, 'sleep'):
            result, logged = self.capture(ci=True)
        self.assertIsNone(result)
        self.assertIn('mergeability still unknown', logged)
        self.assertNotIn('no CI runs observed', logged)


class TransientRecovery(TaskSelection):
    """#70: bounded automatic recovery without duplicate reservations."""

    def setUp(self):
        super().setUp()
        self.events = None
        self.job_map = {}

    def api(self, path, *args, **kwargs):
        base = path.split('?')[0]
        if base == 'issues':
            return [{'number': 7}]
        if base == 'issues/7/events' and self.events is not None:
            return list(self.events)
        return super().api(path, *args, **kwargs)

    def worker_run(self, number=1, conclusion='failure', at='2026-12-01T00:00:00Z',
                   retry_of=0, status='completed'):
        return {'id': 100 + number, 'run_number': number, 'status': status,
                'conclusion': conclusion if status == 'completed' else None,
                'head_branch': 'main',
                'created_at': at, 'updated_at': at,
                'html_url': f'https://github.com/run/{100 + number}',
                'display_title': f"Process issue #7 [{agent.candidate_key(self.candidate())}] retry={retry_of}"}

    def select(self, history, failed_stage='work'):
        for run in history:
            self.job_map.setdefault(run['id'], [{'name': 'task / ' + failed_stage,
                                                 'status': 'completed', 'conclusion': 'failure'}])
        with patch.dict(os.environ, {'AGENT_ENABLED': 'true'}), \
                patch.object(agent, 'REVIEWERS', {'maintainer'}), \
                patch.object(agent, 'api', side_effect=self.api), \
                patch.object(agent, 'BASE', 'develop'), \
                patch.object(agent, 'worker_jobs', side_effect=lambda rid: self.job_map.get(rid, [])):
            return agent.eligible_tasks(
                '', attempted={(7, agent.candidate_key(self.candidate()))}, history=history)

    def test_transient_streak_retries_without_reapproval(self):
        self.assertEqual([t['issue'] for t in self.select([self.worker_run(1)])], [7])

    def test_repeated_transient_failures_stop_at_cap_and_escalate_once(self):
        history = [self.worker_run(n) for n in (1, 2, 3)]
        self.assertEqual(self.select(history), [])
        self.assertEqual(len(self.comments), 1)
        self.assertIn('Automatic recovery stopped after 3', self.comments[0]['body'])
        self.assertIn('run 3:', self.comments[0]['body'])
        self.assertEqual(self.select(history), [])
        self.assertEqual(len(self.comments), 1)

    def test_backoff_cooldown_delays_the_next_attempt(self):
        future = self.worker_run(1, at='2999-01-01T00:00:00Z')
        self.assertEqual(self.select([future]), [])
        self.assertEqual(self.comments, [])

    def test_deterministic_failure_is_not_retried_or_escalated_here(self):
        history = [self.worker_run(1)]
        self.assertEqual(self.select(history, failed_stage='recheck'), [])
        self.assertEqual(self.comments, [])

    def test_publication_gate_stops_automatic_dispatch_after_one_failure(self):
        runs = [self.worker_run(1)]
        self.job_map[runs[0]['id']] = [{
            'name': 'task / work', 'status': 'completed', 'conclusion': 'failure',
            'steps': [{'name': 'Scan publication payload', 'conclusion': 'failure'}],
        }]
        self.assertEqual(self.select(runs), [])
        self.assertEqual(self.comments, [])

    def test_escalation_names_the_failure_class(self):
        # #85: the capped streak must say what kind of failure it stopped on
        # (sanitized stage/conclusion evidence only).
        history = [self.worker_run(n) for n in (1, 2, 3)]
        self.select(history)
        self.assertIn('class model', self.comments[0]['body'])
        self.comments.clear()  # let the deduplicated escalation fire again
        self.job_map.clear()   # with fresh job evidence for the other stage
        self.select(history, failed_stage='prepare')
        self.assertIn('class api', self.comments[0]['body'])

    def test_explicit_human_pause_blocks_recovery(self):
        self.issue['labels'].append({'name': agent.PAUSED})
        self.assertEqual(self.select([self.worker_run(1)]), [])

    def test_revoked_authorization_blocks_recovery(self):
        approval = {'event': 'labeled', 'label': {'name': agent.APPROVED},
                    'actor': {'login': 'maintainer'}, 'created_at': '2026-12-01T00:00:00Z'}
        self.events = [approval, dict(approval, event='unlabeled')]
        self.assertEqual(self.select([self.worker_run(1)]), [])

    def test_active_retry_reserves_the_issue(self):
        failed = self.worker_run(1)
        retry = self.worker_run(2, status='in_progress', retry_of=1)
        active, attempted, unknown = agent.reservations([failed, retry], [])
        self.assertEqual(active, {7})
        self.assertEqual(unknown, [])
        self.assertIn((7, agent.candidate_key(self.candidate())), attempted)

    def test_priority_orders_existing_pr_repair_before_new_work(self):
        tasks = [{'issue': 4, 'kind': 'new'}, {'issue': 3, 'kind': 'ci'},
                 {'issue': 2, 'kind': 'review'}, {'issue': 1, 'kind': 'conflict'}]
        with patch.dict(os.environ, {'AGENT_ENABLED': 'true'}), \
                patch.object(agent, 'REVIEWERS', {'maintainer'}), \
                patch.object(agent, 'api', return_value=[{'number': n} for n in (4, 3, 2, 1)]), \
                patch.object(agent, 'candidate', side_effect=lambda n: next(t for t in tasks if t['issue'] == n)):
            self.assertEqual([t['kind'] for t in agent.eligible_tasks('')],
                             ['conflict', 'review', 'ci', 'new'])


class RecoveryWiring(unittest.TestCase):
    def job(self, name, conclusion='failure'):
        return {'name': 'task / ' + name, 'status': 'completed', 'conclusion': conclusion}

    def test_publish_infrastructure_and_failure_do_not_pause(self):
        import json
        import os
        task = {'issue': 7, 'kind': 'new'}
        for result in ('infrastructure', 'failure'):
            with self.subTest(result=result), \
                    patch.dict(os.environ, {'TASK': json.dumps(task), 'WORK_RESULT': result}), \
                    patch.object(agent, 'candidate', return_value=task), \
                    patch.object(agent, 'pause') as pause, \
                    patch.object(agent, 'git') as git:
                agent.publish()
                pause.assert_not_called()
                git.assert_not_called()

    def test_publish_unknown_result_pauses_fail_closed(self):
        import json
        import os
        task = {'issue': 7, 'kind': 'new'}
        with patch.dict(os.environ, {'TASK': json.dumps(task), 'WORK_RESULT': 'mystery'}), \
                patch.object(agent, 'candidate', return_value=task), \
                patch.object(agent, 'pause') as pause:
            agent.publish()
            pause.assert_called_once()

    def test_ci_exhaustion_requests_independent_diagnosis(self):
        selection = TaskSelection()
        selection.setUp()
        with patch.object(agent, 'api', side_effect=selection.api):
            agent.escalate_ci(7, 8, 'a' * 40, [
                {'name': 'Quality Assurance', 'html_url': 'u',
                 'conclusion': 'timed_out', 'run_attempt': 2},
                {'name': 'CI', 'html_url': 'v', 'conclusion': 'failure'}])
        body = selection.comments[0]['body']
        self.assertIn('<!-- mrmap-diagnosis-request 8 ' + 'a' * 40 + ' -->', body)
        # #85: the blocker names the exit class and attempt, sanitized.
        self.assertIn('timeout attempt 2', body)
        self.assertIn('exit attempt 1', body)

    def test_task_workflow_classifies_infrastructure_without_pause(self):
        from pathlib import Path
        text = (Path(__file__).resolve().parents[1] / '.github/workflows/task.yml').read_text()
        line = next(l for l in text.splitlines() if l.strip().startswith('WORK_RESULT:'))
        self.assertIn("'infrastructure'", line)
        self.assertIn('needs.repair.result == \'skipped\' && needs.preflight.outputs.repairable == \'false\'', line)
        self.assertIn("'preflight_failed'", line)
        dispatcher = (Path(__file__).resolve().parents[1] / '.github/workflows/agent.yml').read_text()
        self.assertIn('AGENT_TRANSIENT_RETRIES: ${{ vars.AGENT_TRANSIENT_RETRIES }}', dispatcher)

    def test_get_reads_retry_transient_status_but_writes_never_replay(self):
        from unittest.mock import MagicMock
        from urllib.error import HTTPError

        def response():
            resp = MagicMock()
            resp.__enter__ = lambda s: s
            resp.headers.get = lambda key, default='': default
            return resp

        def error(code, retry_after=None):
            return HTTPError('https://api.github.com/x', code, 'err',
                             {} if retry_after is None else {'Retry-After': retry_after}, None)

        for err, data, retries in ((error(403, '1'), None, True),
                                   (error(403), None, False),
                                   (error(502), {'x': 1}, False),
                                   # Marker-guarded writes opt in and survive a
                                   # transient answer that advertises Retry-After.
                                   (error(403, '1'), {'body': 'x'}, 'opt-in'),
                                   (error(403), {'body': 'x'}, 'opt-in-denied')):
            with self.subTest(code=err.code, write=data is not None):
                responses = [err] + [response() for _ in range(3)]
                with patch.dict(os.environ, {'GH_TOKEN': 'test'}), \
                        patch.object(agent, 'urlopen', side_effect=responses) as open_, \
                        patch.object(agent.time, 'sleep'), \
                        patch.object(agent.json, 'load', return_value=[]):
                    if retries is True:
                        self.assertEqual(agent.api('issues/7'), [])
                    elif retries == 'opt-in':
                        self.assertEqual(agent.api('issues/7', data=data, retries=2), [])
                    else:
                        with self.assertRaises(RuntimeError):
                            agent.api('issues/7', data=data,
                                      retries=2 if retries == 'opt-in-denied' else 0)
                self.assertEqual(open_.call_count,
                                 2 if retries in (True, 'opt-in') else 1)

    def test_primary_limit_stops_reads_and_writes_without_retry(self):
        from urllib.error import HTTPError
        headers = {'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': '1234567890'}
        for data in (None, {'body': 'x'}):
            with self.subTest(data=data), patch.dict(os.environ, {'GH_TOKEN': 'test'}), \
                    patch.object(agent, 'urlopen', side_effect=HTTPError(
                        'https://api.github.com/x', 403, 'limited', headers, None)) as request, \
                    patch.object(agent.time, 'sleep') as nap:
                with self.assertRaisesRegex(agent.RateLimitExceeded, '1234567890'):
                    agent.api('issues/7', data=data, retries=2)
                request.assert_called_once()
                nap.assert_not_called()

    def test_rate_limit_stops_candidate_scan(self):
        with patch.dict(os.environ, {'AGENT_ENABLED': 'true'}), \
                patch.object(agent, 'REVIEWERS', {'owner'}), \
                patch.object(agent, 'api', return_value=[{'number': 7}, {'number': 8}]), \
                patch.object(agent, 'candidate', side_effect=agent.RateLimitExceeded('limited')) as candidate:
            with self.assertRaises(agent.RateLimitExceeded):
                agent.eligible_tasks('')
            candidate.assert_called_once_with(7)

    def test_read_backoff_survives_a_sustained_secondary_limit(self):
        # 26.12.: secondary limits outliving the old 2x30 s budget failed whole
        # controller scans. Reads now ride out three announced waits (capped)
        # before failing, while permission 403s stay immediately loud.
        from unittest.mock import MagicMock
        from urllib.error import HTTPError

        def response():
            resp = MagicMock()
            resp.__enter__ = lambda s: s
            resp.headers.get = lambda key, default='': default
            return resp

        def error(code, retry_after=None):
            return HTTPError('https://api.github.com/x', code, 'err',
                             {} if retry_after is None else {'Retry-After': retry_after}, None)

        sustained = [error(403, '45')] * 3 + [response()]
        with patch.dict(os.environ, {'GH_TOKEN': 'test'}), \
                patch.object(agent, 'urlopen', side_effect=sustained) as open_, \
                patch.object(agent.time, 'sleep') as nap, \
                patch.object(agent.json, 'load', return_value=[]):
            self.assertEqual(agent.api('issues/7'), [])
        self.assertEqual(open_.call_count, 4)
        self.assertEqual(nap.call_args_list, [((45,),)] * 3)

        # Without an announced wait the floor grows 2/4/8 and the 4th failure raises.
        stubborn = [error(502)] * 4
        with patch.dict(os.environ, {'GH_TOKEN': 'test'}), \
                patch.object(agent, 'urlopen', side_effect=stubborn), \
                patch.object(agent.time, 'sleep') as nap, \
                patch.object(agent.json, 'load', return_value=[]):
            with self.assertRaises(RuntimeError):
                agent.api('issues/7')
        self.assertEqual([c.args[0] for c in nap.call_args_list], [2, 4, 8])

        # Long server-announced waits defer to the next scan, never retry early.
        capped = [error(429, '600'), response()]
        with patch.dict(os.environ, {'GH_TOKEN': 'test'}), \
                patch.object(agent, 'urlopen', side_effect=capped), \
                patch.object(agent.time, 'sleep') as nap, \
                patch.object(agent.json, 'load', return_value=[]):
            with self.assertRaises(agent.RateLimitExceeded):
                agent.api('issues/7')
        nap.assert_not_called()


if __name__ == '__main__':
    unittest.main()
