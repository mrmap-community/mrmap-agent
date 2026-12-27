"""Cross-contract integration coverage for the integrated lifecycle (#72).

The individual contracts from #84 (schema), #86 (dispatch recovery), #87
(validation/reconcile), #85 (failure classes) and the #69 follow-up
(classification) must agree on the same evidence: one shared pre-write
contract drives both the scheduler retry and the status category, an
ambiguous write is never replayed and never reported as retryable,
unattributable runs are isolated instead of causing a global stop, and a
human pause freezes every surface at once.
"""
import io
import json
import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import agent
import dashboard
import review
import review_schema
import status as status_module
from test_review import (ENV, REVIEW_TASK, SHA, FakeGitHub, bot_review, ci_run,
                         finding, issue_fixture, pr_fixture, review_json)

NOW = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)


def review_run(run_number=1, conclusion='failure', title=None):
    return {'id': 900 + run_number, 'run_number': run_number, 'status': 'completed',
            'conclusion': conclusion, 'updated_at': '2026-12-20T10:00:00Z',
            'display_title': title or (
                f'Review PR #1880 [{review.candidate_key(REVIEW_TASK)}] issue #1900 retry=0')}


class SharedRecoveryContract(unittest.TestCase):
    """#87 retry_available and #69 classify_issue must never disagree."""

    def jobs(self, publish='skipped'):
        return [{'name': 'review / validate', 'conclusion': 'failure'},
                {'name': 'review / publish', 'conclusion': publish}]

    def classify(self, jobs, history=None, red_ci=False, review_state=None):
        pr = pr_fixture()
        runs = [dict(ci_run(), conclusion='failure' if red_ci else 'success')]

        def gh(path, *args, **kwargs):
            if path.startswith(f'repos/{agent.REPO}/pulls?'):
                return [dict(pr)]
            if path == f'repos/{agent.REPO}/pulls/1880':
                return {'mergeable': True}
            raise AssertionError(path)

        with patch.dict(os.environ, ENV), \
                patch('status.gh', side_effect=gh), \
                patch('status.permitted_pr', return_value=True), \
                patch('status.pages', return_value=runs), \
                patch('status.review_state', return_value=review_state), \
                patch('status.worker_jobs', return_value=jobs), \
                patch('status.review_role.diagnosis_state', return_value=(False, 0, 0)):
            return status_module.classify_issue(
                1900, issue_fixture(),
                review_history=[review_run()] if history is None else history)

    def retry(self, jobs):
        with patch.object(agent, 'worker_jobs', return_value=jobs), \
                patch.object(agent, 'RETRY_BACKOFF_MINUTES', 30):
            return review.retry_available([review_run()], REVIEW_TASK, now=NOW)

    def test_pre_write_failure_is_retryable_and_categorized_as_retry(self):
        jobs = self.jobs('skipped')
        self.assertTrue(self.retry(jobs))
        category, blocker = self.classify(jobs)
        self.assertEqual(category, 'validation retry')
        self.assertIn('retry', blocker)

    def test_ambiguous_publish_is_never_retryable_and_never_a_retry_category(self):
        for publish in ('failure', 'cancelled', 'timed_out'):
            with self.subTest(publish=publish):
                jobs = self.jobs(publish)
                self.assertFalse(self.retry(jobs))
                category, blocker = self.classify(jobs)
                self.assertEqual(category, 'ambiguous write')
                self.assertIn('maintainer retry', blocker)

    def test_ambiguous_publish_reconciles_read_only(self):
        fake = FakeGitHub()
        with patch.dict(os.environ, ENV), patch('sys.stdout', new_callable=io.StringIO) as out:
            report = review.reconcile(review_run(), REVIEW_TASK, github=fake.api)
        self.assertEqual(fake.posts, [])  # reconciliation never writes
        self.assertIn('MrMap-Review-Reconcile', out.getvalue())
        self.assertIn(report['outcome'], {'published', 'review_without_status',
                                          'status_without_review', 'no_evidence'})

    def test_unattributable_runs_never_become_recovery_evidence(self):
        # #86: an unparseable active identity is isolated with a bounded
        # conservative hold, never a global stop; #69: it is never counted
        # as review recovery evidence either.
        active = {'id': 950, 'status': 'in_progress', 'name': 'MrMap Review task',
                  'path': '.github/workflows/review-work.yml', 'display_title': 'garbage'}
        # The unparseable identity must stay a bounded conservative hold even
        # when the authoritative endpoint is up but the record is unresolvable.
        # Without this stub the refetch reaches GitHub and, once the record is
        # eventually deleted, the run drops to absent and the hold disappears.
        with patch('agent.controller_api', return_value=active), \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            prs, issues, attempted, unknown = review.reservations([active])
        self.assertEqual((prs, issues), (set(), set()))
        self.assertEqual(len(unknown), 1)
        self.assertIn('MrMap-Dispatch-Ambiguous', out.getvalue())
        stale = {'id': 951, 'run_number': 5, 'status': 'completed', 'conclusion': 'failure',
                 'display_title': 'garbage'}
        category, _ = self.classify([{'name': 'review / publish', 'conclusion': 'failure'}],
                                    history=[stale])
        # Green CI and no review state: the unattributable failure is simply
        # not counted as recovery evidence, so no recovery category appears.
        self.assertEqual(category, 'eligible')

    def test_readiness_requires_green_ci_and_the_technical_pass(self):
        category, _ = self.classify([], history=[], red_ci=True,
                                    review_state='ready for human review')
        self.assertEqual(category, 'failed CI')  # a pass never hides red CI
        category, blocker = self.classify([], history=[],
                                          review_state='ready for human review')
        self.assertEqual(category, 'ready for human')
        self.assertIn('human approval', blocker)


class MalformedOutputRecovery(unittest.TestCase):
    """#84 schema + #87 retry: a malformed result recovers through the
    bounded correction loop without ever reaching a write."""

    def test_correction_cycle_reaches_a_publishable_state(self):
        with self.assertRaises(review_schema.ValidationFailure) as ctx:
            review.validate_review({'verdict': 'approve', 'summary': 'ok', 'findings': []}, set())
        instructions = review_schema.correction_instructions(
            'review', {'valid': False, 'code': ctx.exception.code, 'field': 'verdict'})
        self.assertIn('approve', instructions)
        self.assertIn('never invent', instructions.lower())
        safe = review.validate_review(review_json('changes', [finding()]),
                                      {'backend/mrmap/views.py'})
        self.assertEqual(safe['verdict'], 'changes')
        # The failed attempt was pre-write, so the same head stays retryable.
        self.assertTrue(review.pre_write_failure(
            [{'name': 'review / validate', 'conclusion': 'failure'},
             {'name': 'review / publish', 'conclusion': 'skipped'}]))

    def test_publishing_publication_never_counts_as_pre_write(self):
        self.assertFalse(review.pre_write_failure(
            [{'name': 'review / publish', 'conclusion': 'failure'}]))
        self.assertFalse(review.pre_write_failure([]))


class HumanPauseFreezesEverySurface(unittest.TestCase):
    def test_pause_blocks_build_review_and_reports_manual_pause(self):
        paused = issue_fixture(labels=('agent: approved', 'agent: paused'))
        # Build plane.
        from test_agent import TaskSelection
        selection = TaskSelection()
        selection.setUp()
        selection.own_pr()
        selection.issue['labels'].append({'name': agent.PAUSED})
        self.assertIsNone(selection.candidate(ci=True))
        # Review plane: the reviewer never reopens a human-paused issue.
        fake = FakeGitHub(issue=paused)
        with patch.dict(os.environ, ENV), patch.object(review, 'api', fake.api):
            self.assertIsNone(review.candidate(1880))
        # Status plane.
        with patch.dict(os.environ, ENV):
            category, blocker = status_module.classify_issue(1900, paused)
        self.assertEqual(category, 'manual pause')
        self.assertIn('remove', blocker.lower())  # actionable recovery condition
        # Control Center plane.
        body = dashboard.render([], {1900: paused}, NOW, {1900: ('manual pause', blocker)})
        self.assertIn('**manual pause** (1)', body)


class RestartIdempotency(unittest.TestCase):
    def test_repeated_scans_replay_nothing(self):
        # A fully successful review never reaches the dispatch plane at all:
        # candidate() saw the native verdict and eligibility dropped it (#87).
        with patch.dict(os.environ, ENV), \
                patch.object(review, 'worker_history', return_value=[review_run(conclusion='success')]), \
                patch.object(review, 'eligible_reviews', return_value=[]), \
                patch.object(review, 'dispatch_one') as dispatch:
            for _ in range(3):  # controller restarts / repeated wakeups
                review.dispatch_scan([], set(), set(), set())
            dispatch.assert_not_called()
        # A success that left no native evidence (#2338 shape - the only shape
        # eligibility can pass) replays inside the bounded transient budget
        # and stops there: repeated scans can never replay without end.
        history = [review_run(conclusion='success')]
        for expected in (1, 2):  # TRANSIENT_RETRIES is 3: two replays fit
            with patch.dict(os.environ, ENV), \
                    patch.object(review, 'worker_history', return_value=list(history)), \
                    patch.object(review, 'eligible_reviews', return_value=[REVIEW_TASK]), \
                    patch.object(review, 'dispatch_one') as dispatch:
                review.dispatch_scan([], set(), set(), set())
            self.assertEqual(dispatch.call_count, 1)
            history.append(review_run(run_number=len(history) + 1, conclusion='success'))
        with patch.dict(os.environ, ENV), \
                patch.object(review, 'worker_history', return_value=history), \
                patch.object(review, 'eligible_reviews', return_value=[REVIEW_TASK]), \
                patch.object(review, 'dispatch_one') as dispatch, \
                patch('sys.stdout', new_callable=io.StringIO):
            review.dispatch_scan([], set(), set(), set())
            dispatch.assert_not_called()
        # A completed run with an unattributable title reserves nothing and
        # replays nothing either (#86 completed-record isolation).
        with patch.dict(os.environ, ENV), \
                patch.object(review, 'worker_history', return_value=[]), \
                patch.object(review, 'eligible_reviews', return_value=[]), \
                patch.object(review, 'dispatch_one') as dispatch:
            prs, issues, attempted, unknown = review.reservations(
                [{'id': 952, 'status': 'completed', 'name': 'MrMap Review task',
                  'path': '.github/workflows/review-work.yml', 'display_title': 'garbage'}])
            self.assertEqual((prs, issues, unknown), (set(), set(), []))
            review.dispatch_scan([], set(), prs, attempted)
            dispatch.assert_not_called()


if __name__ == '__main__':
    unittest.main()
