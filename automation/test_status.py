import unittest
from status import phase_of, task_groups, ci_phase, apply_review, OPTIONS
from agent import APPROVED, DISPLAY_LABELS, PAUSED, REPO, issue_revision


class StatusTests(unittest.TestCase):
    def test_running_runner(self):
        self.assertEqual(phase_of({'work': {'status': 'in_progress', 'runner_name': 'mrmap-runner-04'}}), ('working', 'mrmap-runner-04'))

    def test_running_docker_runner(self):
        name = 'mrmap-runner-docker-0123456789ab'
        self.assertEqual(phase_of({'work': {'status': 'in_progress', 'runner_name': name}}), ('working', name))

    def test_hosted_not_runner(self):
        self.assertEqual(phase_of({'preflight': {'status': 'in_progress', 'runner_name': 'GitHub Actions 1'}}), ('validating', ''))

    def test_repair(self):
        self.assertEqual(phase_of({'repair': {'status': 'in_progress', 'runner_name': 'mrmap-runner-02'}}), ('repairing', 'mrmap-runner-02'))

    def test_skipped(self):
        self.assertEqual(phase_of({'work': {'conclusion': 'skipped'}}), (None, ''))

    def test_matrix(self):
        self.assertEqual(set(task_groups({}, [{'name': 'task (1910) / work'}, {'name': 'task (1911) / work'}])), {1910, 1911})

    def test_direct(self):
        self.assertEqual(set(task_groups({'display_title': 'Process issue #1910'}, [{'name': 'work'}])), {1910})

    def test_cancelled(self):
        self.assertEqual(phase_of({'work': {'conclusion': 'cancelled'}}), ('cancelled', ''))

    def test_ci_failure_distinct_from_agent_failure(self):
        self.assertEqual(ci_phase([{'status': 'completed', 'conclusion': 'failure'}]), 'ci failed')
        self.assertNotEqual(OPTIONS['ci failed'], OPTIONS['failed'])
        self.assertEqual(OPTIONS['ci failed'], ('ec548c39', '7438f164', '56069303'))

    def test_wait_for_remaining_ci(self):
        self.assertEqual(ci_phase([{'status': 'completed', 'conclusion': 'failure'},
                                   {'status': 'in_progress', 'conclusion': None}]), 'awaiting CI')

    def test_ci_success(self):
        self.assertEqual(ci_phase([{'status': 'completed', 'conclusion': 'success'}]), 'review')

    def test_ci_cancelled_not_completed_successfully(self):
        self.assertEqual(ci_phase([{'status': 'completed', 'conclusion': 'cancelled'}]), 'ci failed')

    def test_ci_label_does_not_invalidate_task(self):
        issue = {'title': 'Bug', 'state': 'open', 'labels': [{'name': 'agent: approved'}]}
        before = issue_revision(issue)
        issue['labels'].append({'name': 'agent: ci failed'})
        self.assertIn('agent: ci failed', DISPLAY_LABELS)
        self.assertEqual(issue_revision(issue), before)

    def test_adopted_pr_status_uses_existing_branch(self):
        from unittest.mock import patch
        from status import pr_phase
        from agent import REPO
        pr = {'state': 'open', 'number': 1876, 'user': {'login': 'mrmap-agent-bot'},
              'head': {'sha': 'a' * 40, 'ref': 'agent/issue-1779-v2',
                       'repo': {'full_name': REPO}}, 'base': {'ref': 'develop'}}
        with patch('status.gh', side_effect=[[pr], []]) as gh, patch(
                'status.pages', return_value=[{'id': 1, 'event': 'pull_request',
                'workflow_id': 1, 'status': 'completed', 'conclusion': 'failure'}]):
            self.assertEqual(pr_phase(1779), 'ci failed')
            self.assertIn('issue-1779-v2', gh.call_args_list[0].args[0])
        pr['user']['login'] = 'wrong'
        with patch('status.gh', side_effect=[[pr], []]):
            self.assertIsNone(pr_phase(1779))

    def test_read_retry(self):
        from unittest.mock import patch
        from subprocess import CompletedProcess
        from status import run_api
        with patch('status.subprocess.run', side_effect=[
            CompletedProcess([], 1, '', 'gh: Server Error (HTTP 502)'),
            CompletedProcess([], 0, '{}', '')]) as run, patch('status.time.sleep'):
            self.assertEqual(run_api(['gh'], read_only=True).returncode, 0)
            self.assertEqual(run.call_count, 2)

    def test_no_retry_for_write_or_forbidden(self):
        from unittest.mock import patch
        from subprocess import CompletedProcess
        from status import run_api
        for read, code in [(False, 502), (True, 403)]:
            with patch('status.subprocess.run', return_value=CompletedProcess([], 1, '', f'HTTP {code}')) as run:
                self.assertEqual(run_api(['gh'], read_only=read).returncode, 1)
                self.assertEqual(run.call_count, 1)


    def test_current_native_approval_is_ready_for_human_review(self):
        from unittest.mock import patch
        from status import review_state
        sha = 'a' * 40
        pr = {'number': 2019, 'head': {'sha': sha}, 'base': {'ref': 'develop'}}
        review = {'id': 1, 'state': 'APPROVED', 'user': {'login': 'review-bot'},
                  'body': 'MrMap-Review-Commit: ' + sha, 'commit_id': sha}
        with patch('status.gh', return_value=[pr]), patch('status.permitted_pr', return_value=True), patch(
                'status.review_bot', return_value='review-bot'), patch('status.rest_pages', return_value=[review]):
            self.assertEqual(review_state(1281), 'ready for human review')

    def test_marker_cannot_override_native_review_commit(self):
        from unittest.mock import patch
        from status import review_state
        sha = 'a' * 40
        pr = {'number': 2019, 'head': {'sha': sha}, 'base': {'ref': 'develop'}}
        review = {'id': 1, 'state': 'APPROVED', 'user': {'login': 'review-bot'},
                  'body': 'MrMap-Review-Commit: ' + sha, 'commit_id': 'b' * 40}
        with patch('status.gh', side_effect=[[pr], []]), patch('status.permitted_pr', return_value=True), patch(
                'status.review_bot', return_value='review-bot'), patch('status.rest_pages', return_value=[review]):
            self.assertIsNone(review_state(1281))

    def test_approved_issues_without_build_history_are_tracked(self):
        from unittest.mock import patch
        from status import tracked_numbers
        def gh(path, **kwargs):
            if 'labels=agent%3A%20approved' in path:
                self.assertIn('state=open', path)
                return [[{'number': 1499}, {'number': 2024, 'pull_request': {}}]]
            return [[]]
        with patch('status.gh', side_effect=gh):
            self.assertEqual(tracked_numbers({7: {}}, {8: {'run': {'text': 'old run'}}}), {7, 8, 1499})

    def test_latest_current_review_overrides_older_approval(self):
        from unittest.mock import patch
        from status import review_state
        sha = 'a' * 40
        pr = {'number': 2019, 'head': {'sha': sha}, 'base': {'ref': 'develop'}}
        review = {'id': 1, 'state': 'APPROVED', 'user': {'login': 'review-bot'},
                  'body': 'MrMap-Review-Commit: ' + sha, 'commit_id': sha}
        newer = dict(review, id=2, state='CHANGES_REQUESTED')
        with patch('status.gh', return_value=[pr]), patch('status.permitted_pr', return_value=True), patch(
                'status.review_bot', return_value='review-bot'), patch('status.rest_pages', return_value=[review, newer]):
            self.assertEqual(review_state(1281), 'changes requested')


    def test_comment_verdict_readiness_respects_blocker_counts(self):
        import json
        from unittest.mock import patch
        from status import review_state
        sha = 'a' * 40
        pr = {'number': 2019, 'head': {'sha': sha}, 'base': {'ref': 'develop'}}
        for verdict, p0, p1, p2, p3, expected in [
            ('comment', 0, 0, 0, 1, 'ready for human review'),
            ('comment', 0, 0, 3, 4, 'ready for human review'),
            ('comment', 0, 1, 0, 0, 'review failed'),
            ('comment', None, 0, 0, 1, 'review failed'),
            ('pass', 0, 1, 0, 0, 'review failed'),
            ('changes', 0, 1, 0, 0, 'changes requested'),
        ]:
            with self.subTest(verdict=verdict, p0=p0, p1=p1, p2=p2):
                meta = dict(verdict=verdict, sha=sha, p0=p0, p1=p1, p2=p2, p3=p3)
                review = {'id': 1, 'state': 'COMMENTED', 'user': {'login': 'review-bot'},
                          'commit_id': sha,
                          'body': 'MrMap-Review-Commit: ' + sha + '\n<!-- MrMap-Review-Meta: '
                                  + json.dumps(meta) + ' -->'}
                with patch('status.gh', return_value=[pr]), patch('status.permitted_pr', return_value=True), patch(
                        'status.review_bot', return_value='review-bot'), patch('status.rest_pages', return_value=[review]):
                    self.assertEqual(review_state(1281), expected)


class ReconcileFailureTests(unittest.TestCase):
    """#69: a stale task failure must not mask newer PR evidence."""

    HEAD = 'a' * 40
    FAILED_AT = '2026-12-18T10:00:00Z'

    def setUp(self):
        self.pr = {'number': 2000, 'state': 'open',
                   'head': {'sha': self.HEAD, 'ref': 'agent/issue-1281',
                            'repo': {'full_name': REPO}},
                   'base': {'ref': 'develop'}, 'user': {'login': 'mrmap-agent-bot'}}
        self.ci_ok = {'id': 9, 'workflow_id': 1, 'event': 'pull_request',
                      'status': 'completed', 'conclusion': 'success',
                      'created_at': '2026-12-18T12:00:00Z'}
        self.task = ('failed', '', 'run-link', False, self.FAILED_AT)

    def resolve(self, task=None, state='open', labels=(APPROVED,), review=None,
                runs=(), prs=None, permitted=True):
        from unittest.mock import patch
        from status import resolve_phase
        with patch('status.gh', return_value=prs if prs is not None else [dict(self.pr)]), \
                patch('status.permitted_pr', return_value=permitted), \
                patch('status.pages', return_value=[dict(self.ci_ok)] if runs == () else list(runs)), \
                patch('status.review_state', return_value=review):
            return resolve_phase(1281, task or self.task, state, set(labels))

    def test_stale_failure_with_newer_green_head(self):
        self.assertEqual(self.resolve(), ('review', None))

    def test_failure_on_current_head_stands(self):
        stale_ci = dict(self.ci_ok, created_at='2026-12-18T09:00:00Z')
        self.assertEqual(self.resolve(runs=[stale_ci]), ('failed', None))

    def test_failure_without_pr_stands(self):
        self.assertEqual(self.resolve(prs=[]), ('failed', None))

    def test_stale_failure_pending_ci_never_ready(self):
        pending = dict(self.ci_ok, status='in_progress', conclusion=None)
        phase, review = self.resolve(runs=[pending], review='ready for human review')
        self.assertEqual(phase, 'awaiting CI')
        self.assertIsNone(review)

    def test_new_success_does_not_hide_older_failed_required_workflow_on_same_head(self):
        old_red = dict(self.ci_ok, id=8, workflow_id=2, conclusion='failure',
                       created_at='2026-12-18T09:00:00Z')
        self.assertEqual(self.resolve(runs=[old_red, self.ci_ok], review='ready for human review'),
                         ('ci failed', None))
        old_pending = dict(old_red, status='in_progress', conclusion=None)
        self.assertEqual(self.resolve(runs=[old_pending, self.ci_ok], review='technical review passed'),
                         ('awaiting CI', None))

    def test_stale_failure_failed_ci_shows_ci_failure(self):
        red = dict(self.ci_ok, conclusion='failure')
        self.assertEqual(self.resolve(runs=[red]), ('ci failed', None))

    def test_current_blocking_review_not_masked(self):
        self.assertEqual(self.resolve(review='changes requested'),
                         ('changes requested', 'changes requested'))

    def test_draft_pr_never_ready(self):
        self.assertEqual(self.resolve(prs=[dict(self.pr, draft=True)]), ('failed', None))

    def test_invalid_identity_never_ready(self):
        self.assertEqual(self.resolve(permitted=False), ('failed', None))

    def test_failure_without_recorded_time_stands(self):
        self.assertEqual(self.resolve(task=('failed', '', 'run-link', False, '')),
                         ('failed', None))

    def test_closed_issue_is_done_despite_failure(self):
        self.assertEqual(self.resolve(state='closed'), ('done', None))

    def test_explicit_human_pause_preserved(self):
        self.assertEqual(self.resolve(labels=(APPROVED, PAUSED)), ('paused', None))

    def test_active_task_phase_shown_without_evidence_queries(self):
        task = ('working', 'mrmap-runner-02', 'run-link', True, '')
        self.assertEqual(self.resolve(task=task), ('working', None))

    def test_unapproved_issue_never_takes_agent_phase(self):
        self.assertEqual(self.resolve(labels=()), ('unapproved', None))

    def test_apply_review_keeps_ci_gate_authoritative(self):
        self.assertEqual(apply_review('awaiting CI', 'ready for human review'),
                         ('awaiting CI', None))
        self.assertEqual(apply_review('ci failed', 'changes requested'),
                         ('ci failed', 'changes requested'))
        self.assertEqual(apply_review('approved', None), ('approved', None))
