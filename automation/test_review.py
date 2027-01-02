"""Regression coverage for the independent reviewer role (no live API calls).

Covers discovery, race-free admission, formal review publication, correction
handover, cycle limits, stale-result fences, the human gate and the workflow
security contracts. The final class simulates the full review-correction
lifecycle against an in-memory GitHub.
"""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import yaml

import agent
import review
import review_schema
import dashboard
import status as status_module

ROOT = Path(__file__).resolve().parents[1]
SHA = 'a' * 40
SHA2 = 'b' * 40
KEY64 = 'a' * 64
ENV = {'CONTROLLER_REF': 'main', 'AGENT_ENABLED': 'true', 'AGENT_REVIEW_ENABLED': 'true',
       'AGENT_PARALLEL': '2', 'AGENT_REVIEW_PARALLEL': '1', 'AGENT_BATCH': '10', 'REQUESTED_ISSUE': '', 'REQUESTED_REVIEW': '',
       'ADMISSION_KEY': '', 'ADMISSION_RETRY_OF': '0', 'GITHUB_RUN_ID': '900',
       'AGENT_REVIEW_BOT_LOGIN': 'mrmap-review-bot[bot]', 'AGENT_BOT_LOGIN': 'mrmap-opencode[bot]',
       'AGENT_BASE_BRANCH': 'develop',
       # Budget numbers are asserted literally throughout this suite; the controller
       # job exports repo variables into the same process, so pin them here. Without
       # this, raising AGENT_REVIEW_MAX_CYCLES once failed the whole controller scan
       # (25.12.: discovery never ran because three-cycle fixtures met a five-cycle gate).
       'AGENT_REVIEW_MAX_CYCLES': '3', 'AGENT_DIAGNOSIS_MAX_PER_PR': '2'}
REVIEW_TASK = {'pr': 1880, 'issue': 1900, 'kind': 'review', 'branch': 'agent/issue-1900',
               'base': 'develop', 'sha': SHA, 'cycles': 0, 'issue_updated': 'c' * 64}


def pr_fixture(number=1880, sha=SHA, state='open', draft=False, ref='agent/issue-1900'):
    return {'number': number, 'state': state, 'draft': draft, 'body': 'Closes #1900',
            'head': {'sha': sha, 'ref': ref, 'repo': {'full_name': 'mrmap-community/mrmap'}},
            'base': {'ref': 'develop'}, 'user': {'login': 'mrmap-opencode[bot]'}}


def issue_fixture(state='open', labels=('agent: approved',)):
    return {'number': 1900, 'state': state, 'title': 'fix: something', 'body': 'acceptance',
            'labels': [{'name': name} for name in labels], 'assignees': [], 'milestone': None}


def ci_run(conclusion='success', status='completed'):
    return {'id': 11, 'workflow_id': 21, 'event': 'pull_request', 'head_branch': 'agent/issue-1900',
            'status': status, 'conclusion': conclusion, 'name': 'Quality Assurance',
            'html_url': 'https://github.com/mrmap-community/mrmap/actions/runs/11'}


def finding(priority='P1', path='backend/mrmap/views.py', line=42, category='correctness'):
    return {'priority': priority, 'path': path, 'line': line, 'category': category,
            'description': 'Missing object-level permission check.',
            'scenario': 'Anonymous user reads another organization object.',
            'impact': 'Data leak.', 'fix': 'Add the permission class and a test.',
            'test': 'Add a 403 regression test.'}


def review_json(verdict='changes', findings=None, model='local/review'):
    return {'verdict': verdict, 'summary': 'Reviewed against the issue criteria.',
            'findings': findings if findings is not None else [finding()], 'model': model}


def bot_review_body(sha=SHA, verdict='changes', fingerprints=(), cycles=1):
    meta = {'v': 1, 'verdict': verdict, 'sha': sha, 'model': 'local/review', 'cycles': cycles,
            'run': 900, 'fingerprints': sorted(fingerprints), 'p0': 0, 'p1': 0, 'p2': 0, 'p3': 0}
    return (f'**MrMap technical review**\n\nMrMap-Review-Commit: {sha}\n'
            '<!-- MrMap-Review-Meta: ' + json.dumps(meta, separators=(',', ':')) + ' -->')


def bot_review(sha=SHA, state='CHANGES_REQUESTED', fingerprints=(), review_id=501):
    return {'id': review_id, 'state': state, 'commit_id': sha, 'user': {'login': 'mrmap-review-bot[bot]'},
            'body': bot_review_body(sha, 'changes' if state == 'CHANGES_REQUESTED' else 'pass',
                                    fingerprints), 'submitted_at': '2026-12-18T10:00:00Z'}


class FakeGitHub:
    """Minimal in-memory GitHub for the exact endpoints the reviewer uses."""

    def __init__(self, pr=None, issue=None, runs=None, reviews=None, comments=None, files=None,
                 issue_comments=None, events=None, jobs=None, statuses=None):
        self.pr = pr or pr_fixture()
        self.issue = issue or issue_fixture()
        self.runs = runs if runs is not None else [ci_run()]
        self.reviews = reviews or []
        self.comments = comments or []
        self.issue_comments = issue_comments or []
        self.jobs = jobs if jobs is not None else []
        self.statuses = statuses if statuses is not None else []
        self.events = events if events is not None else [
            {'event': 'labeled', 'label': {'name': agent.PAUSED},
             'actor': {'login': review.review_bot()}, 'created_at': '2026-12-20T10:00:00Z'}]
        self.files = files or [{'filename': 'backend/mrmap/views.py', 'status': 'modified',
                                'additions': 5, 'deletions': 1}]
        self.posts = []

    def api(self, path, data=None, missing=False, pages=False, **kwargs):
        if data is not None:
            self.posts.append((path, data))
            return {'html_url': f'https://github.com/{agent.REPO}/pull/1880#review',
                    'commit_id': data.get('commit_id')}
        base = path.split('?')[0]
        if base == 'pulls/1880':
            return self.pr
        if base == 'issues/1900/events':
            return self.events
        if base == 'issues/1900/comments':
            return self.issue_comments
        if base == 'issues/1900':
            return self.issue
        if base == 'actions/runs':
            return self.runs
        if base.startswith('actions/runs/') and base.endswith('/jobs'):
            return self.jobs
        if base.startswith('commits/') and base.endswith('/status'):
            return self.statuses
        if base == 'pulls/1880/reviews':
            return self.reviews
        if base == 'pulls/1880/comments':
            return self.comments
        if base == 'pulls/1880/files':
            return self.files
        if base == 'pulls':
            return [self.pr] if self.pr['state'] == 'open' else []
        raise AssertionError('unexpected GET ' + path)

    def posts_to(self, path):
        return [data for posted, data in self.posts if posted == path]


class CandidateTests(unittest.TestCase):
    def setUp(self):
        # Review fixtures print 'Skipping...' like production scans; keep
        # the Actions log free of self-test noise (assertions capture on their own).
        redir = patch('sys.stdout', new_callable=io.StringIO)
        redir.start()
        self.addCleanup(redir.stop)

    def env(self):
        patcher = patch.dict(os.environ, ENV)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_green_ci_open_pr_is_a_candidate(self):
        self.env()
        fake = FakeGitHub()
        with patch.object(review, 'api', fake.api):
            task = review.candidate(1880)
        self.assertEqual(task['sha'], SHA)
        self.assertEqual(task['pr'], 1880)
        self.assertEqual(task['cycles'], 0)

    def test_failed_or_running_ci_is_never_reviewed_early(self):
        self.env()
        for conclusion, run_status in (('failure', 'completed'), ('success', 'in_progress')):
            with self.subTest(conclusion=conclusion, status=run_status):
                fake = FakeGitHub(runs=[ci_run(conclusion, run_status)])
                with patch.object(review, 'api', fake.api):
                    self.assertIsNone(review.candidate(1880))

    def test_head_commit_is_reviewed_exactly_once(self):
        self.env()
        fake = FakeGitHub(reviews=[bot_review(sha=SHA)])
        with patch.object(review, 'api', fake.api):
            self.assertIsNone(review.candidate(1880))

    def test_mismatched_or_missing_native_commit_does_not_consume_review_cycle(self):
        self.env()
        for commit_id in (SHA2, None):
            with self.subTest(commit_id=commit_id):
                record = bot_review(sha=SHA)
                record['commit_id'] = commit_id
                fake = FakeGitHub(reviews=[record])
                with patch.object(review, 'api', fake.api):
                    task = review.candidate(1880)
                self.assertEqual(task['sha'], SHA)
                self.assertEqual(task['cycles'], 0)

    def test_new_commit_triggers_a_re_review_with_a_new_candidate(self):
        self.env()
        fake = FakeGitHub(pr=pr_fixture(sha=SHA2), reviews=[bot_review(sha=SHA)])
        with patch.object(review, 'api', fake.api):
            task = review.candidate(1880)
        self.assertEqual(task['sha'], SHA2)
        self.assertEqual(task['cycles'], 1)
        self.assertNotEqual(review.candidate_key(task), review.candidate_key(REVIEW_TASK))

    def test_draft_paused_and_unapproved_are_excluded(self):
        self.env()
        for pr, issue in ((pr_fixture(draft=True), None),
                          (None, issue_fixture(labels=('agent: approved', 'agent: paused'))),
                          (None, issue_fixture(labels=('needs info',)))):
            with self.subTest(pr=bool(pr)):
                fake = FakeGitHub(pr=pr or pr_fixture(), issue=issue or issue_fixture())
                with patch.object(review, 'api', fake.api):
                    self.assertIsNone(review.candidate(1880))

    def test_cycle_budget_stops_discovery(self):
        self.env()
        marked = [bot_review(sha=SHA[:39] + c, review_id=500 + i) for i, c in enumerate('abc')]
        fake = FakeGitHub(pr=pr_fixture(sha=SHA2), reviews=marked)
        with patch.object(review, 'api', fake.api):
            self.assertIsNone(review.candidate(1880))

    def test_reviewer_own_reviews_never_requeue_the_same_head(self):
        self.env()
        # A COMMENT review (e.g. non-blocking notes) also marks the head as reviewed.
        fake = FakeGitHub(reviews=[bot_review(sha=SHA, state='COMMENTED')])
        with patch.object(review, 'api', fake.api):
            self.assertIsNone(review.candidate(1880))


class ReviewRetryBudgetTests(unittest.TestCase):
    """A single failed review attempt must not fence its head forever."""

    def env(self):
        patcher = patch.dict(os.environ, ENV)
        patcher.start()
        self.addCleanup(patcher.stop)

    def quiet(self):
        redir = patch('sys.stdout', new_callable=io.StringIO)
        redir.start()
        self.addCleanup(redir.stop)

    def review_run(self, conclusion, minutes_ago, run_number, status='completed', key=KEY64):
        from datetime import timedelta
        stamp = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).strftime('%Y-%m-%dT%H:%M:%SZ')
        return {'id': run_number, 'run_number': run_number, 'status': status,
                'conclusion': conclusion if status == 'completed' else None,
                'created_at': stamp, 'updated_at': stamp,
                'display_title': f'Review PR #1880 [{key}] issue #1900 retry=0'}

    def test_bounded_retry_of_a_died_review_attempt(self):
        self.env()
        identity = (1880, KEY64)
        one = [self.review_run('failure', 60, 1)]
        self.assertTrue(review.review_retry_available(one, identity))
        recent = [self.review_run('failure', 10, 1)]
        self.assertFalse(review.review_retry_available(recent, identity))  # backoff not elapsed
        two = [self.review_run('failure', 120, 1), self.review_run('failure', 10, 2)]
        self.assertFalse(review.review_retry_available(two, identity))     # backoff scales with streak
        capped = [self.review_run('failure', 60 * (i + 1), i) for i in range(agent.TRANSIENT_RETRIES)]
        self.assertFalse(review.review_retry_available(capped, identity))  # budget spent
        # A success without native evidence (the pre-check candidate() makes) is a
        # silent death too: #2338 published a 'successful' review that never landed.
        self.assertTrue(review.review_retry_available(
            [self.review_run('success', 60, 1)], identity))                # silent success retries
        self.assertTrue(review.review_retry_available(
            [self.review_run('failure', 180, 1), self.review_run('success', 60, 2)], identity))
        self.assertFalse(review.review_retry_available(                  # both shapes share the cap
            [self.review_run('success', 60 * (i + 1), i) for i in range(agent.TRANSIENT_RETRIES)], identity))
        self.assertFalse(review.review_retry_available(
            [self.review_run('cancelled', 60, 1)], identity))              # operator action
        broken = [self.review_run('failure', 60, 1)]
        broken[0]['updated_at'] = 'garbage'
        self.assertFalse(review.review_retry_available(broken, identity))  # unparseable: fail closed

    def test_exhausted_fence_says_so_on_the_issue_and_pauses(self):
        # A fence that keeps finding evidence-free runs must not end at a
        # per-scan print: exhaustion pauses the issue loudly (same audit shape
        # as every other terminal review state).
        self.env()
        self.quiet()
        task = dict(REVIEW_TASK)
        key = review.candidate_key(task)
        fake = FakeGitHub()

        def api(path, data=None, **kwargs):
            if data is not None:
                fake.posts.append((path, data))
                return {'html_url': 'https://github.test/x'}
            if str(path).startswith('pulls?') or 'state=open' in str(path):
                return [pr_fixture()]
            return fake.api(path, data=None, **kwargs)

        dead = [self.review_run('success', 60 * (i + 1), i, key=key)
                for i in range(agent.TRANSIENT_RETRIES)]
        with patch.object(review, 'api', api), \
             patch.object(agent, 'api', fake.api), \
             patch.object(review, 'candidate', lambda pn: dict(task)), \
             patch.object(review, 'worker_history', lambda: dead), \
             patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(review.eligible_reviews('', (), {(1880, key)}), [])
        self.assertIn('transient review budget exhausted', out.getvalue())
        labels = [d for p, d in fake.posts if p.endswith('issues/1900/labels')]
        self.assertIn({'labels': ['agent: review failed']}, labels)
        self.assertIn({'labels': [agent.PAUSED]}, labels)

    def test_fenced_head_reopens_on_retry_or_says_exhausted(self):
        self.env()
        self.quiet()
        task = dict(REVIEW_TASK)
        key = review.candidate_key(task)
        attempted = {(1880, key)}
        with patch.object(review, 'candidate', lambda pn: dict(task)), \
             patch.object(review, 'api', lambda *a, **k: [pr_fixture()]), \
             patch.object(review, 'worker_history',
                          lambda: [self.review_run('failure', 60, 1, key=key)]):
            self.assertEqual([t['pr'] for t in review.eligible_reviews('', (), attempted)], [1880])
        out = io.StringIO()
        with patch.object(review, 'candidate', lambda pn: dict(task)), \
             patch.object(review, 'api', lambda *a, **k: [pr_fixture()]), \
             patch.object(agent, 'api', lambda *a, **k: {}), \
             patch.object(review, 'worker_history',
                          lambda: [self.review_run('failure', 60 * (i + 1), i, key=key)
                                   for i in range(agent.TRANSIENT_RETRIES)]), \
             patch('sys.stdout', out):
            self.assertEqual(review.eligible_reviews('', (), attempted), [])
        self.assertIn('transient review budget exhausted', out.getvalue())


class ReviewBudgetExhaustionTests(unittest.TestCase):
    """Cycles plus diagnosis spent must pause the issue, not skip every scan in silence."""

    def test_exhaustion_pauses_with_failed_label_and_reason(self):
        patcher = patch.dict(os.environ, ENV)
        patcher.start()
        self.addCleanup(patcher.stop)
        marked = [bot_review(sha=SHA[:39] + c, review_id=500 + i) for i, c in enumerate('abc')]
        plans = [{'user': {'login': review.review_bot()}, 'created_at': '2026-12-21T10:00:00Z',
                  'body': f'<!-- mrmap-diagnosis 1880 {SHA[:39] + c} {"d" * 64} -->\nplan'}
                 for c in ('e', 'f')]
        fake = FakeGitHub(pr=pr_fixture(sha=SHA2), reviews=marked, issue_comments=plans)
        with patch.object(review, 'api', fake.api), \
             patch.object(agent, 'api', fake.api), \
             patch('sys.stdout', new_callable=io.StringIO):
            self.assertIsNone(review.candidate(1880))
        self.assertIn({'labels': ['agent: review failed']}, fake.posts_to('issues/1900/labels'))
        self.assertIn({'labels': [agent.PAUSED]}, fake.posts_to('issues/1900/labels'))
        self.assertTrue(any('exhausted' in (data.get('body') or '')
                            for data in fake.posts_to('issues/1900/comments')))
        self.assertTrue(any('exhausted' in (data.get('body') or '')
                            for data in fake.posts_to('issues/1880/comments')))


class DispatchTests(unittest.TestCase):
    def env(self, **overrides):
        patcher = patch.dict(os.environ, {**ENV, **overrides})
        patcher.start()
        self.addCleanup(patcher.stop)
        agent._REFETCH_CACHE.clear()
        self.addCleanup(agent._REFETCH_CACHE.clear)

    def review_run(self, task=REVIEW_TASK, n=1, run_status='in_progress', retry_of=0):
        return {'id': 300 + n, 'run_number': n, 'status': run_status, 'head_branch': 'main',
                'name': 'MrMap Review task', 'path': '.github/workflows/review-work.yml',
                'display_title': f"Review PR #{task['pr']} [{review.candidate_key(task)}] "
                                 f"issue #{task['issue']} retry={retry_of}"}

    def test_parallel_events_cannot_produce_duplicate_review_jobs(self):
        self.env()
        active = self.review_run()
        prs, issues, attempted, unknown = review.reservations([active, active])
        self.assertEqual((prs, issues), ({1880}, {1900}))
        self.assertEqual(unknown, [])
        self.assertEqual(attempted, {(1880, review.candidate_key(REVIEW_TASK))})
        with patch.object(review, 'worker_history', return_value=[active]), \
                patch.object(review, 'eligible_reviews', return_value=[REVIEW_TASK]) as select, \
                patch.object(review, 'dispatch_one') as dispatch:
            review.dispatch_scan([active], set(), prs, attempted)
            select.assert_not_called()  # No free review slot: no API scan.
            dispatch.assert_not_called()

    def test_completed_history_still_suppresses_the_same_candidate(self):
        self.env()
        done = self.review_run(run_status='completed')
        prs, issues, attempted, unknown = review.reservations([done])
        self.assertEqual((prs, issues, unknown), (set(), set(), []))
        with patch.object(review, 'worker_history', return_value=[done]), \
                patch.object(review, 'eligible_reviews', return_value=[REVIEW_TASK]), \
                patch.object(review, 'dispatch_one') as dispatch:
            review.dispatch_scan([], set(), prs, attempted | {(1880, review.candidate_key(REVIEW_TASK))})
            dispatch.assert_not_called()

    def test_ambiguous_review_identity_recovers_by_authoritative_refetch(self):
        # #86 production replay: the list projection exposed only the workflow
        # name for an active review run (50710312454). The authoritative record
        # resolves it within the scan; no global stop, no duplicate dispatch.
        self.env()
        stale = {'id': 400, 'status': 'in_progress', 'name': 'MrMap Review task',
                 'path': '.github/workflows/review-work.yml',
                 'display_title': 'MrMap Review task'}
        with patch.object(review.agent, 'controller_api', return_value=self.review_run()) as fetch:
            prs, issues, attempted, unknown = review.reservations([stale])
        self.assertEqual((prs, issues), ({1880}, {1900}))
        self.assertEqual(unknown, [])
        fetch.assert_called_once_with('actions/runs/400', missing=True)

    def test_persistent_ambiguous_review_identity_holds_review_only(self):
        # #86: a run that stays unknown produces an actionable blocked reason
        # and a conservative per-scan hold — never an exception loop and never
        # an unsafe ignore.
        self.env()
        stale = {'id': 401, 'status': 'in_progress', 'name': 'MrMap Review task',
                 'path': '.github/workflows/review-work.yml', 'display_title': 'garbage'}
        with patch.object(review.agent, 'controller_api', return_value=stale):
            prs, issues, attempted, unknown = review.reservations([stale])
        self.assertEqual((prs, issues, attempted), (set(), set(), set()))
        self.assertEqual([record['run'] for record in unknown], [401])
        self.assertEqual(unknown[0]['reason'], 'unrecognized active review identity')
        with patch.object(review, 'worker_history', return_value=[]), \
                patch.object(review, 'eligible_reviews') as select, \
                patch.object(review, 'dispatch_one') as dispatch:
            review.dispatch_scan([], set(), prs, attempted, unknown)
            select.assert_not_called()
            dispatch.assert_not_called()
        # An explicit maintainer retry stays closed while the identity is ambiguous.
        with patch.dict(os.environ, {'REQUESTED_REVIEW': '1880'}):
            with self.assertRaises(ValueError):
                review.dispatch_scan([], set(), prs, attempted, unknown)

    def test_deleted_review_record_is_dropped_not_reserved(self):
        # The list projection can outlive a deleted run record. The 404 from the
        # authoritative endpoint is definitive: the ghost is dropped log-only,
        # so it neither holds a shared slot nor closes review admission.
        self.env()
        ghost = {'id': 401, 'status': 'in_progress', 'name': 'MrMap Review task',
                 'path': '.github/workflows/review-work.yml', 'display_title': 'garbage'}
        with patch.object(review.agent, 'controller_api', return_value=None) as fetch:
            prs, issues, attempted, unknown = review.reservations([ghost])
        self.assertEqual((prs, issues, attempted, unknown), (set(), set(), set(), []))
        fetch.assert_called_once_with('actions/runs/401', missing=True)

    def test_unrelated_review_named_run_is_isolated(self):
        # #86: isolation only when proven unrelated by the authoritative path.
        self.env()
        impostor = {'id': 402, 'status': 'in_progress', 'name': 'MrMap Review task',
                    'display_title': 'weekly report'}
        authoritative = dict(impostor, path='.github/workflows/dashboard.yml')
        with patch.object(review.agent, 'controller_api', return_value=authoritative):
            prs, issues, attempted, unknown = review.reservations([impostor])
        self.assertEqual((prs, issues, attempted, unknown), (set(), set(), set(), []))

    def test_completed_ambiguous_review_never_consumes_capacity(self):
        self.env()
        done = {'id': 403, 'status': 'completed', 'name': 'MrMap Review task',
                'path': '.github/workflows/review-work.yml', 'display_title': 'garbage'}
        prs, issues, attempted, unknown = review.reservations([done])
        self.assertEqual((prs, issues, unknown), (set(), set(), []))

    def test_free_slot_dispatches_once_and_history_never_replays(self):
        self.env()
        with patch.object(review, 'worker_history', return_value=[]), \
                patch.object(review, 'eligible_reviews', return_value=[REVIEW_TASK]), \
                patch.object(review, 'dispatch_one') as dispatch:
            review.dispatch_scan([], set(), set(), set())
            dispatch.assert_called_once_with(REVIEW_TASK, 0)
        done = self.review_run(run_status='completed')
        with patch.object(review, 'worker_history', return_value=[done]), \
                patch.object(review, 'eligible_reviews', return_value=[REVIEW_TASK]), \
                patch.object(review, 'dispatch_one') as dispatch:
            review.dispatch_scan([], set(), set(), set())
            dispatch.assert_not_called()

    def test_silent_success_is_redispatched_within_the_retry_budget(self):
        # The #2338 shape: the last attempt concluded success yet candidate()
        # found no native review, so eligibility let it through. dispatch_scan
        # must not veto it on the #87 rule (that rule guards ambiguous writes,
        # and this run wrote nothing verifiable) - it replays once within the
        # bounded budget and stops at the cap.
        self.env()
        settled = dict(self.review_run(run_status='completed'), conclusion='success',
                       updated_at='2020-01-01T00:00:00Z')
        with patch.object(review, 'worker_history', return_value=[settled]), \
                patch.object(review, 'eligible_reviews', return_value=[REVIEW_TASK]), \
                patch.object(review, 'dispatch_one') as dispatch:
            review.dispatch_scan([], set(), set(), set())
            dispatch.assert_called_once_with(REVIEW_TASK, settled['run_number'])
        spent = [dict(self.review_run(run_status='completed'), conclusion='success',
                      updated_at='2020-01-01T00:00:00Z', run_number=n, id=400 + n)
                 for n in range(1, agent.TRANSIENT_RETRIES + 1)]
        with patch.object(review, 'worker_history', return_value=spent), \
                patch.object(review, 'eligible_reviews', return_value=[REVIEW_TASK]), \
                patch.object(review, 'dispatch_one') as dispatch, \
                patch('sys.stdout', new_callable=io.StringIO):
            review.dispatch_scan([], set(), set(), set())
            dispatch.assert_not_called()

    def test_attempted_older_reviews_do_not_starve_new_candidates(self):
        self.env(AGENT_REVIEW_PARALLEL='2')
        old = [dict(REVIEW_TASK, pr=1800 + i, issue=1800 + i) for i in range(2)]
        new = [dict(REVIEW_TASK, pr=2000 + i, issue=2000 + i) for i in range(3)]
        history = [self.review_run(task=t, n=i + 1, run_status='completed') for i, t in enumerate(old)]
        with patch.object(review, 'worker_history', return_value=history), \
                patch.object(review, 'eligible_reviews', return_value=old + new), \
                patch.object(review, 'dispatch_one') as dispatch:
            review.dispatch_scan([], set(), set(), set())
            self.assertEqual([c.args for c in dispatch.call_args_list], [(new[0], 0), (new[1], 0)])

    def test_failed_diagnosis_retries_after_backoff_without_replaying_publish(self):
        self.env()
        task = dict(REVIEW_TASK, kind='diagnosis')
        old = dict(self.review_run(task=task, run_status='completed'),
                   conclusion='failure', updated_at='2020-01-01T00:00:00Z')
        jobs = [{'name': 'review / work', 'conclusion': 'failure'},
                {'name': 'review / publish', 'conclusion': 'success'}]
        with patch.object(review, 'worker_history', return_value=[old]), \
                patch.object(review, 'eligible_reviews', return_value=[task]), \
                patch.object(agent, 'worker_jobs', return_value=jobs), \
                patch.object(review, 'dispatch_one') as dispatch:
            review.dispatch_scan([], set(), set(), set())
            dispatch.assert_called_once_with(task, 1)
            jobs[1]['conclusion'] = 'failure'
            dispatch.reset_mock()
            review.dispatch_scan([], set(), set(), set())
            dispatch.assert_not_called()

    def test_retry_respects_budget_and_backoff(self):
        from datetime import datetime, timezone
        task = dict(REVIEW_TASK, kind='diagnosis')
        old = dict(self.review_run(task=task, run_status='completed'),
                   conclusion='failure', updated_at='2026-12-20T13:00:00Z')
        with patch.object(agent, 'worker_jobs', return_value=[{'name': 'review / work', 'conclusion': 'failure'}]), \
                patch.object(agent, 'TRANSIENT_RETRIES', 3), patch.object(agent, 'RETRY_BACKOFF_MINUTES', 30):
            self.assertFalse(review.retry_available([old], task, datetime(2026, 12, 20, 13, 29, tzinfo=timezone.utc)))
            self.assertTrue(review.retry_available([old], task, datetime(2026, 12, 20, 13, 30, tzinfo=timezone.utc)))
            self.assertFalse(review.retry_available([old, dict(old, run_number=2), dict(old, run_number=3)], task))

    def test_new_build_reservation_blocks_same_scan_review(self):
        self.env()
        task = dict(REVIEW_TASK, kind='ci')
        with patch.object(agent, 'worker_history', return_value=[]), \
                patch.object(agent, 'active_controller_runs', return_value=[]), \
                patch.object(agent, 'reservations', return_value=(set(), set(), [])), \
                patch.object(review, 'reservations', return_value=(set(), set(), set(), [])), \
                patch.object(agent, 'eligible_tasks', return_value=[task]), \
                patch.object(agent, 'dispatch_one'), patch.object(review, 'dispatch_scan') as scan:
            agent.dispatch()
            self.assertEqual(scan.call_args.args[1], {task['issue']})

    def test_manual_request_is_the_only_replay_path(self):
        self.env(REQUESTED_REVIEW='1880')
        done = self.review_run(run_status='completed')
        with patch.object(review, 'worker_history', return_value=[done]), \
                patch.object(review, 'eligible_reviews', return_value=[REVIEW_TASK]), \
                patch.object(review, 'dispatch_one') as dispatch:
            review.dispatch_scan([], set(), set(), set())
            dispatch.assert_called_once_with(REVIEW_TASK, 1)

    def test_disabled_reviewer_starts_nothing(self):
        self.env(AGENT_REVIEW_ENABLED='false')
        with patch.object(review, 'worker_history') as history, \
                patch.object(review, 'dispatch_one') as dispatch:
            review.dispatch_scan([], set(), set(), set())
            history.assert_not_called()
            dispatch.assert_not_called()
        with patch.dict(os.environ, {'REQUESTED_REVIEW': '1880'}):
            with self.assertRaisesRegex(ValueError, 'disabled'):
                review.dispatch_scan([], set(), set(), set())

    def test_global_shutdown_blocks_manual_review_requests(self):
        self.env(AGENT_ENABLED='false', REQUESTED_REVIEW='1880')
        with patch.object(agent, 'worker_history') as history, \
                patch.object(review, 'dispatch_one') as dispatch:
            agent.dispatch()
            history.assert_not_called()
            dispatch.assert_not_called()

    def test_dispatcher_wires_review_after_build_and_serializes_per_issue(self):
        self.env()
        build_task = {'issue': 1900, 'kind': 'new', 'sha': SHA, 'issue_updated': 'c' * 64}
        with patch.object(agent, 'worker_history', return_value=[]), \
                patch.object(agent, 'active_controller_runs', return_value=[]), \
                patch.object(agent, 'reservations', return_value=({1900}, set(), [])), \
                patch.object(review, 'reservations', return_value=({1880}, {1801}, set(), [])), \
                patch.object(agent, 'eligible_tasks', return_value=[build_task]) as select, \
                patch.object(agent, 'dispatch_one'), \
                patch.object(review, 'dispatch_scan') as scan:
            agent.dispatch()
            # Build admission excludes issues under active review; review sees the union too.
            self.assertEqual(select.call_args[0][1], {1900, 1801})
            scan.assert_called_once_with([], {1900, 1801}, {1880}, set(), [])

    def test_review_run_identity_is_not_a_build_identity(self):
        self.env()
        record = self.review_run()
        self.assertIsNone(agent.worker_identity(record))
        self.assertEqual(review.worker_identity(record), (1880, review.candidate_key(REVIEW_TASK), 1900, 0))


class AdmissionFenceTests(unittest.TestCase):
    def check(self, current, previous=(), task=REVIEW_TASK, key=None, retry_of=0):
        with patch.dict(os.environ, {**ENV, 'ADMISSION_KEY': key or review.candidate_key(REVIEW_TASK),
                                     'ADMISSION_RETRY_OF': str(retry_of), 'GITHUB_RUN_ID': str(current['id'])}), \
                patch.object(review, 'worker_history', return_value=[*previous, current]):
            return review.admission_allowed(task)

    def test_first_attempt_allowed_duplicate_after_failure_is_not(self):
        first = {'id': 301, 'run_number': 1, 'status': 'in_progress', 'head_branch': 'main',
                 'display_title': f'Review PR #1880 [{review.candidate_key(REVIEW_TASK)}] issue #1900 retry=0'}
        duplicate = dict(first, id=302, run_number=2)
        self.assertTrue(self.check(first))
        self.assertFalse(self.check(duplicate, [dict(first, status='completed', conclusion='failure')]))

    def test_stale_candidate_or_invisible_record_never_admitted(self):
        first = {'id': 301, 'run_number': 1, 'status': 'in_progress', 'head_branch': 'main',
                 'display_title': f'Review PR #1880 [{review.candidate_key(REVIEW_TASK)}] issue #1900 retry=0'}
        self.assertFalse(self.check(first, task=dict(REVIEW_TASK, sha=SHA2)))
        with patch.dict(os.environ, {**ENV, 'ADMISSION_KEY': review.candidate_key(REVIEW_TASK),
                                     'GITHUB_RUN_ID': '999'}), \
                patch.object(review, 'worker_history', return_value=[first]):
            with self.assertRaisesRegex(RuntimeError, 'Cannot verify'):
                review.admission_allowed(REVIEW_TASK)


class PublicationTests(unittest.TestCase):
    def env(self, **overrides):
        patcher = patch.dict(os.environ, {**ENV, 'TASK': json.dumps(REVIEW_TASK),
                                          'WORK_RESULT': 'success', **overrides})
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_review(self, data):
        handle = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
        json.dump(data, handle)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def publish(self, fake, data):
        with patch.dict(os.environ, {'REVIEW_JSON': self.write_review(data)}), \
                patch.object(review, 'api', fake.api), patch.object(agent, 'api', fake.api):
            review.publish(1880)

    def test_findings_are_published_as_a_formal_review_with_inline_comments(self):
        self.env()
        fake = FakeGitHub()
        self.publish(fake, review_json())
        posted = fake.posts_to('pulls/1880/reviews')
        self.assertEqual(len(posted), 1)
        payload = posted[0]
        self.assertEqual(payload['event'], 'REQUEST_CHANGES')
        self.assertEqual(payload['commit_id'], SHA)
        self.assertEqual(payload['comments'][0]['path'], 'backend/mrmap/views.py')
        self.assertEqual(payload['comments'][0]['line'], 42)
        self.assertIn('MrMap-Review-Commit: ' + SHA, payload['body'])
        self.assertIn('MrMap-Review-Meta', payload['body'])
        statuses = fake.posts_to('statuses/' + SHA)
        self.assertEqual(statuses[0]['state'], 'failure')
        self.assertEqual(statuses[0]['context'], 'MrMap Technical Review')

    def test_inline_422_fallback_remains_pinned_to_analyzed_commit(self):
        self.env()

        class InlineRejected(FakeGitHub):
            def api(self, path, data=None, **kwargs):
                if path == 'pulls/1880/reviews' and data and 'comments' in data:
                    self.posts.append((path, dict(data)))
                    self.pr = pr_fixture(sha=SHA2)
                    raise RuntimeError('GitHub API 422 invalid inline position')
                return super().api(path, data, **kwargs)

        fake = InlineRejected()
        self.publish(fake, review_json())
        attempts = fake.posts_to('pulls/1880/reviews')
        self.assertEqual(len(attempts), 2)
        self.assertEqual([attempt['commit_id'] for attempt in attempts], [SHA, SHA])
        self.assertNotIn('comments', attempts[1])
        self.assertEqual(fake.posts_to('statuses/' + SHA2), [])

    def test_unexpected_native_commit_never_sets_status_or_pauses(self):
        self.env(AGENT_REVIEW_MAX_CYCLES='1')

        class WrongCommit(FakeGitHub):
            def api(self, path, data=None, **kwargs):
                result = super().api(path, data, **kwargs)
                if path == 'pulls/1880/reviews' and data:
                    result['commit_id'] = SHA2
                return result

        fake = WrongCommit()
        with self.assertRaisesRegex(RuntimeError, 'does not match'):
            self.publish(fake, review_json())
        self.assertEqual(len(fake.posts_to('pulls/1880/reviews')), 1)
        self.assertEqual(fake.posts_to('statuses/' + SHA), [])
        self.assertEqual(fake.posts_to('issues/1900/labels'), [])

    def test_technical_pass_does_not_replace_human_approval(self):
        self.env()
        fake = FakeGitHub()
        self.publish(fake, review_json('pass', []))
        payload = fake.posts_to('pulls/1880/reviews')[0]
        # Default: no automated APPROVE; the human gate keeps its required approval.
        self.assertEqual(payload['event'], 'COMMENT')
        self.assertIn('technical review passed', payload['body'])
        self.assertEqual(fake.posts_to('statuses/' + SHA)[0]['state'], 'success')
        with patch.dict(os.environ, {'AGENT_REVIEW_APPROVE': 'true'}):
            fake = FakeGitHub()
            self.publish(fake, review_json('pass', []))
            self.assertEqual(fake.posts_to('pulls/1880/reviews')[0]['event'], 'APPROVE')

    def test_advisory_findings_never_block(self):
        self.env()
        fake = FakeGitHub()
        self.publish(fake, review_json('comment', [finding('P3'), finding('P2', line=None)]))
        payload = fake.posts_to('pulls/1880/reviews')[0]
        self.assertEqual(payload['event'], 'COMMENT')
        self.assertEqual(len(payload['comments']), 1)
        self.assertEqual(fake.posts_to('statuses/' + SHA)[0]['state'], 'success')

    def test_malformed_finding_location_degrades_to_body_note(self):
        # Live failure (PR #2002): one finding with a path outside the diff
        # raised and discarded the entire review. It must survive as a body note.
        self.env()
        fake = FakeGitHub()
        bad = finding('P2')
        bad['path'], bad['line'] = '/etc/passwd', 0
        bad['description'] = 'Hallucinated location outside the diff.'
        self.publish(fake, review_json('changes', [finding('P1'), bad]))
        payload = fake.posts_to('pulls/1880/reviews')[0]
        self.assertEqual(payload['event'], 'REQUEST_CHANGES')
        self.assertEqual([c['path'] for c in payload['comments']], ['backend/mrmap/views.py'])
        self.assertIn('Hallucinated location outside the diff.', payload['body'])
        self.assertEqual(fake.posts_to('statuses/' + SHA)[0]['state'], 'failure')

    def test_duplicate_publication_at_a_reviewed_head_is_discarded(self):
        self.env()
        fake = FakeGitHub(reviews=[bot_review(sha=SHA)])
        self.publish(fake, review_json())
        self.assertEqual(fake.posts_to('pulls/1880/reviews'), [])
        self.assertEqual(fake.posts_to('statuses/' + SHA), [])

    def test_stale_review_is_never_published(self):
        self.env()
        fake = FakeGitHub(pr=pr_fixture(sha=SHA2))
        self.publish(fake, review_json())
        self.assertEqual(fake.posts_to('pulls/1880/reviews'), [])
        self.assertEqual(fake.posts_to('statuses/' + SHA), [])

    def test_paused_issue_discards_the_result(self):
        self.env()
        fake = FakeGitHub(issue=issue_fixture(labels=('agent: approved', 'agent: paused')))
        self.publish(fake, review_json())
        self.assertEqual(fake.posts_to('pulls/1880/reviews'), [])

    def test_existing_findings_are_not_duplicated(self):
        self.env()
        fp = review.fingerprint({**finding(), 'fingerprint': None})
        comment = {'user': {'login': 'mrmap-review-bot[bot]'}, 'in_reply_to_id': None,
                   'path': 'backend/mrmap/views.py', 'line': 42,
                   'body': 'prior\n<!-- MrMap-Finding: ' + fp + ' -->'}
        fake = FakeGitHub(comments=[comment])
        self.publish(fake, review_json())
        payload = fake.posts_to('pulls/1880/reviews')[0]
        self.assertNotIn('comments', payload)

    def test_repeated_identical_findings_hold_for_diagnosis(self):
        self.env()
        fp = review.fingerprint({**finding(), 'fingerprint': None})
        fake = FakeGitHub(reviews=[bot_review(sha=SHA[:39] + '0', fingerprints=[fp])])
        self.publish(fake, review_json())
        self.assertEqual(len(fake.posts_to('pulls/1880/reviews')), 1)
        self.assertEqual(fake.posts_to('issues/1900/labels'), [])
        self.assertEqual(len(fake.posts_to('issues/1880/comments')), 0)

    def test_max_cycles_holds_after_the_final_review(self):
        self.env(AGENT_REVIEW_MAX_CYCLES='3')
        task = dict(REVIEW_TASK, cycles=2)
        with patch.dict(os.environ, {'TASK': json.dumps(task)}):
            fake = FakeGitHub()
            self.publish(fake, review_json())
        self.assertEqual(len(fake.posts_to('pulls/1880/reviews')), 1)
        self.assertEqual(fake.posts_to('issues/1900/labels'), [])

    def test_model_or_tool_failure_is_contained(self):
        self.env(WORK_RESULT='failure')
        fake = FakeGitHub()
        self.publish(fake, review_json())
        self.assertEqual(fake.posts_to('pulls/1880/reviews'), [])
        self.assertEqual(fake.posts_to('statuses/' + SHA)[0]['state'], 'failure')
        # Structurally broken reviews fail; merely malformed finding locations
        # degrade to body notes (see test_malformed_finding_location_degrades_to_body_note).
        for broken in ({}, {'verdict': 'approve'}, {'verdict': 'pass', 'summary': 'x', 'findings': 'no'},
                       {'verdict': 'pass', 'summary': 'x', 'findings': [finding(priority='P9')]}):
            with self.subTest(data=broken):
                fake = FakeGitHub()
                with patch.dict(os.environ, {'WORK_RESULT': 'success'}), self.assertRaises(ValueError):
                    self.publish(fake, broken)
                self.assertEqual(fake.posts_to('pulls/1880/reviews'), [])

    def test_rejected_review_is_still_fail_closed_but_logged(self):
        # The fail-closed contract is unchanged (ValueError, nothing posted), but the
        # offending value is now surfaced so a re-dispatching review can be diagnosed.
        self.env()
        fake = FakeGitHub()
        with self.assertRaises(ValueError):
            with patch('sys.stdout', new_callable=io.StringIO) as out:
                self.publish(fake, {'verdict': 'approve',
                                    'summary': 'looks good to me', 'findings': []})
        logged = out.getvalue()
        self.assertIn('Invalid review verdict', logged)
        self.assertIn('approve', logged)
        self.assertEqual(fake.posts_to('pulls/1880/reviews'), [])

    def test_rejected_review_preview_is_single_capped_line(self):
        # Model output must never smuggle a new `::` workflow command onto its own
        # log line: the preview collapses to one physical line and stays size-capped.
        self.env()
        fake = FakeGitHub()
        hostile = {'verdict': 'pass',
                   'summary': '::error::pwn\n::set-env::NAME=VALUE\n' + 'a' * 7000,
                   'findings': []}
        with self.assertRaises(ValueError):
            with patch('sys.stdout', new_callable=io.StringIO) as out:
                self.publish(fake, hostile)
        logged = out.getvalue()
        preview_lines = [ln for ln in logged.splitlines() if 'Refused output preview' in ln]
        self.assertEqual(len(preview_lines), 1)
        self.assertLessEqual(len(preview_lines[0]), 500)

    def test_missing_description_degrades_instead_of_rejecting(self):
        # A finding without the optional `description` headline (scenario/impact/fix carry
        # the substance) must not discard the whole review — observed live on PR #2011,
        # where a complete review was rejected only for this omitted field.
        data = review_json('comment', [{
            'priority': 'P3', 'path': 'backend/mrmap/views.py', 'line': 42,
            'category': 'correctness',
            'scenario': 'A judgement runs with a mixed-offset timestamp.',
            'impact': 'An expired approval may still be honoured.',
            'fix': 'Normalize both sides before comparing.',
            'test': 'Add a regression test.',
        }])
        safe = review.validate_review(data, {'backend/mrmap/views.py'})
        self.assertEqual(safe['verdict'], 'comment')
        self.assertEqual(len(safe['findings']), 1)
        self.assertEqual(safe['findings'][0]['description'], '')
        self.assertEqual(safe['findings'][0]['impact'], 'An expired approval may still be honoured.')

    def test_blank_or_oversized_description_degrades(self):
        blank = {'priority': 'P3', 'path': 'a.py', 'line': 1, 'category': 'correctness',
                 'scenario': 's', 'impact': 'i', 'fix': 'f', 'test': '', 'description': '   '}
        safe = review.validate_review(review_json('pass', [blank]), {'a.py'})
        self.assertEqual(safe['findings'][0]['description'], '')
        longd = dict(blank, description='x' * 5000)
        safe = review.validate_review(review_json('comment', [longd]), {'a.py'})
        self.assertLessEqual(len(safe['findings'][0]['description']), 4000)

    def test_substantive_fields_are_still_required(self):
        # Only the headline is optional; dropping substance must still fail closed.
        for missing in ('scenario', 'impact', 'fix', 'category'):
            broken = {k: v for k, v in finding().items() if k != missing}
            with self.subTest(missing=missing):
                with self.assertRaises(ValueError):
                    review.validate_review(review_json('changes', [broken]), {'backend/mrmap/views.py'})

    def test_finding_without_description_is_published(self):
        self.env()
        fake = FakeGitHub()
        f = finding()
        f.pop('description')
        self.publish(fake, review_json('changes', [f]))
        posted = fake.posts_to('pulls/1880/reviews')
        self.assertEqual(len(posted), 1)
        body = posted[0]['comments'][0]['body']
        self.assertIn('Scenario:', body)
        self.assertIn('[P1] correctness', body)
        self.assertNotIn('correctness** —', body)  # no dangling em-dash without a headline

    def test_nested_review_object_is_unwrapped(self):
        # Observed live on PR #2009: the whole review was wrapped under a top-level
        # 'review' key, discarding a complete valid review. Unwrapping must recover it,
        # promoting the outer model when the inner object carries none.
        outer = {'review': {'pr': 2009, 'verdict': 'pass', 'summary': 'Looks good.',
                            'findings': [], 'prior_findings_status': 'none'},
                 'model': 'local/build'}
        safe = review.validate_review(outer, set())
        self.assertEqual(safe['verdict'], 'pass')
        self.assertEqual(safe['model'], 'local/build')
        self.assertEqual(safe['findings'], [])

    def test_nested_review_with_unsafe_inner_verdict_still_fails_closed(self):
        # The unwrap must not weaken verdict normalisation: a nested 'approve' (never a
        # valid verdict) still raises rather than being silently accepted.
        outer = {'review': {'verdict': 'approve', 'summary': 'x', 'findings': []},
                 'model': 'm'}
        with self.assertRaises(ValueError):
            review.validate_review(outer, set())

    def test_finding_field_synonyms_are_promoted(self):
        # Observed live on PR #2008: a complete P1 blocker used synonym field names
        # (file/reproduction/regression_test). Promote them onto the canonical schema so
        # the substantive review is preserved instead of discarded.
        item = {'priority': 'P1', 'category': 'tests',
                'file': 'backend/a/tests_x.py', 'line': '134-135, 155',
                'description': 'Contract fixture suite is red on its own head.',
                'reproduction': 'Run the note acceptance command in django-tests.',
                'impact': 'The stated acceptance command fails.',
                'fix': 'Fence the two KVP examples as http.',
                'regression_test': 'tests_x must pass under manage.py test.'}
        safe = review.validate_review(review_json('changes', [item]),
                                      {'backend/a/tests_x.py'})
        self.assertEqual(safe['verdict'], 'changes')  # P1 blocker preserved
        fnd = safe['findings'][0]
        self.assertEqual(fnd['path'], 'backend/a/tests_x.py')
        self.assertEqual(fnd['scenario'], 'Run the note acceptance command in django-tests.')
        self.assertEqual(fnd['test'], 'tests_x must pass under manage.py test.')
        self.assertEqual(fnd['priority'], 'P1')

    def test_missing_required_field_without_synonym_still_fails_closed(self):
        # Only recognised synonyms rescue a field; a genuinely missing required field
        # (and a blank synonym, which carries no substance) must still raise.
        base = {k: v for k, v in finding().items() if k not in ('scenario', 'test')}
        with self.assertRaises(ValueError):
            review.validate_review(review_json('changes', [base]), {'backend/mrmap/views.py'})
        blank_syn = dict(base, reproduction='   ')
        with self.assertRaises(ValueError):
            review.validate_review(review_json('changes', [blank_syn]), {'backend/mrmap/views.py'})

    def test_synonym_finding_is_published_and_blocks(self):
        # End-to-end: a synonym P1 blocker publishes as a blocking review with its
        # substance (scenario/impact/fix) in the body, not silently dropped.
        self.env()
        fake = FakeGitHub()
        item = {'priority': 'P1', 'category': 'tests', 'file': 'backend/mrmap/views.py',
                'line': 42, 'description': 'Missing permission check.',
                'reproduction': 'Anonymous user reads another organization object.',
                'impact': 'Data leak.', 'fix': 'Add the permission class and a test.'}
        self.publish(fake, review_json('changes', [item]))
        posted = fake.posts_to('pulls/1880/reviews')
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0].get('event'), 'REQUEST_CHANGES')
        body = posted[0]['comments'][0]['body']
        self.assertIn('Anonymous user reads another organization object.', body)
        self.assertIn('[P1] tests', body)

    def test_invalid_verdict_is_repaired_toward_safety(self):
        safe = review.validate_review(review_json('pass', [finding('P0')]), {'backend/mrmap/views.py'})
        self.assertEqual(safe['verdict'], 'changes')
        safe = review.validate_review(review_json('changes', []), set())
        self.assertEqual(safe['verdict'], 'comment')

    def test_mentions_in_model_output_are_neutralized(self):
        self.env()
        fake = FakeGitHub()
        data = review_json('comment', [dict(finding('P2'), description='ping @evil @maintainer')])
        self.publish(fake, data)
        body = fake.posts_to('pulls/1880/reviews')[0]['body'] + json.dumps(
            fake.posts_to('pulls/1880/reviews')[0].get('comments', []))
        self.assertNotIn('@evil', body)
        self.assertNotIn('@maintainer', body)


def diagnosis_request_comment(pn=1880, sha=SHA):
    return {'user': {'login': agent.BOT}, 'body': f'<!-- mrmap-diagnosis-request {pn} {sha} -->'}


def diagnosis_plan_comment(pn=1880, sha=SHA, key='e' * 64):
    return {'user': {'login': review.review_bot()}, 'body': '**MrMap independent diagnosis** — confidence: medium\n\nplan text\n\n'
                    f'<!-- mrmap-diagnosis {pn} {sha} {key} -->'}


def automated_pause_comment(pn=1880, sha=SHA):
    return {'user': {'login': review.review_bot()}, 'created_at': '2026-12-20T10:00:01Z',
            'body': f'<!-- mrmap-review-automated-pause {pn} {sha} -->\n'
                    f'MrMap review automation paused itself on head `{sha[:10]}`.'}


def diagnosis_json(root_cause='Runner network flaked during dependency checkout.',
                   plan=None, confidence='medium', model='local/review'):
    return {'root_cause': root_cause,
            'plan': plan if plan is not None else
            [{'action': 'Re-run the failed job on a healthy runner',
              'evidence': 'https://github.com/mrmap-community/mrmap/actions/runs/11'}],
            'confidence': confidence, 'model': model}


DIAGNOSIS_TASK = {**REVIEW_TASK, 'kind': 'diagnosis'}


class SchemaContractTests(unittest.TestCase):
    """#84: one versioned schema contract shared by prompt, worker and the
    trusted publish host; sanitized machine-readable rejections; bounded
    correction rounds; a malformed result can never publish or pass."""

    def env(self, task=None, **overrides):
        patcher = patch.dict(os.environ, {**ENV, 'TASK': json.dumps(task or REVIEW_TASK),
                                          'WORK_RESULT': 'success', **overrides})
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, data):
        handle = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
        json.dump(data, handle)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def _run(self, command, fake, data, task=None):
        error = None
        with patch.dict(os.environ, {'REVIEW_JSON': self.write(data)}), \
                patch.object(review, 'api', fake.api), patch.object(agent, 'api', fake.api), \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            try:
                getattr(review, command)(1880)
            except ValueError as exc:
                error = exc
        return error, out.getvalue()

    def run_publish(self, fake, data, task=None):
        return self._run('publish', fake, data, task)

    def run_validate(self, fake, data, task=None):
        return self._run('validate', fake, data, task)

    def test_unsupported_verdict_fails_with_machine_readable_reason(self):
        # Production replay (#745, #1887): verdict 'approve' must fail closed with
        # an actionable machine-readable reason and publish nothing at all.
        self.env()
        fake = FakeGitHub()
        error, logged = self.run_publish(fake, {'verdict': 'approve', 'summary': 'ok',
                                                'findings': []})
        self.assertIsInstance(error, review_schema.ValidationFailure)
        self.assertEqual(error.code, 'unsupported_verdict')
        line = next(ln for ln in logged.splitlines() if review_schema.FAILURE_MARKER in ln)
        record = json.loads(line.split(' ', 1)[1])
        self.assertEqual(record['code'], 'unsupported_verdict')
        self.assertEqual(record['kind'], 'review')
        self.assertEqual(record['pr'], 1880)
        self.assertEqual(record['sha'], SHA)
        self.assertFalse(record['valid'])
        # Green CI alone must not produce a technical status, a review or a label.
        self.assertEqual(fake.posts_to('pulls/1880/reviews'), [])
        self.assertEqual(fake.posts_to('statuses/' + SHA), [])
        self.assertEqual(fake.posts_to('issues/1900/labels'), [])

    def test_p0_finding_with_invalid_verdict_never_passes(self):
        # An ambiguous verdict combined with a blocker must never be interpreted
        # as a pass: the whole result is rejected before any publication.
        self.env()
        fake = FakeGitHub()
        error, _ = self.run_publish(fake, {'verdict': 'approve', 'summary': 'ok',
                                           'findings': [finding('P0')]})
        self.assertEqual(error.code, 'unsupported_verdict')
        self.assertEqual(fake.posts_to('pulls/1880/reviews'), [])
        self.assertEqual(fake.posts_to('statuses/' + SHA), [])

    def test_missing_or_invalid_scenario_fails_closed(self):
        # Production replay (#1602): invalid finding scenario.
        self.env()
        for broken in ({k: v for k, v in finding().items() if k != 'scenario'},
                       dict(finding(), scenario=123), dict(finding(), scenario='   ')):
            with self.subTest(scenario=broken.get('scenario')):
                fake = FakeGitHub()
                error, logged = self.run_publish(fake, review_json('changes', [broken]))
                self.assertEqual(error.code, 'invalid_finding_scenario')
                self.assertIn('"code":"invalid_finding_scenario"', logged)
                self.assertEqual(fake.posts_to('pulls/1880/reviews'), [])

    def test_wrong_field_types_fail_closed(self):
        self.env()
        for broken, code in ((dict(finding(), category=5), 'invalid_finding_category'),
                             (dict(finding(), impact=None), 'invalid_finding_impact'),
                             (dict(finding(), fix=[]), 'invalid_finding_fix'),
                             (dict(finding(), priority='P9'), 'invalid_priority')):
            with self.subTest(field=code):
                fake = FakeGitHub()
                error, _ = self.run_publish(fake, review_json('changes', [broken]))
                self.assertEqual(error.code, code)
                self.assertEqual(fake.posts_to('pulls/1880/reviews'), [])

    def test_findings_list_shape_is_enforced(self):
        # Production replay (#1693, #1906): nested review object / invalid list.
        self.env()
        for broken, code in (({'verdict': 'pass', 'summary': 'x', 'findings': 'no'},
                              'findings_not_list'),
                             ({'verdict': 'pass', 'summary': 'x', 'findings': {'a': 1}},
                              'findings_not_list'),
                             ({'verdict': 'pass', 'summary': 'x',
                               'findings': [finding() for _ in range(review_schema.MAX_FINDINGS + 1)]},
                              'findings_too_many')):
            with self.subTest(findings=broken['findings'].__class__.__name__):
                fake = FakeGitHub()
                error, _ = self.run_publish(fake, broken)
                self.assertEqual(error.code, code)
                self.assertEqual(fake.posts_to('pulls/1880/reviews'), [])

    def test_nested_review_object_replay_recovers_or_fails(self):
        # Production replay: a nested valid review is recovered; a nested
        # ambiguous verdict still fails closed.
        self.env()
        fake = FakeGitHub()
        error, _ = self.run_publish(fake, {'review': {'verdict': 'pass', 'summary': 'Good.',
                                                      'findings': []}, 'model': 'm'})
        self.assertIsNone(error)
        self.assertEqual(fake.posts_to('pulls/1880/reviews')[0]['commit_id'], SHA)
        fake = FakeGitHub()
        error, _ = self.run_publish(fake, {'review': {'verdict': 'approve', 'summary': 'x',
                                                      'findings': []}})
        self.assertEqual(error.code, 'unsupported_verdict')

    def test_published_counts_match_findings(self):
        # Counts are derived from the validated findings, never trusted from the model.
        self.env()
        fake = FakeGitHub()
        error, _ = self.run_publish(fake, review_json('changes', [finding('P0'), finding('P2')]))
        self.assertIsNone(error)
        body = fake.posts_to('pulls/1880/reviews')[0]['body']
        meta = json.loads(review.META.search(body).group(1))
        self.assertEqual((meta['p0'], meta['p1'], meta['p2'], meta['p3']), (1, 0, 1, 0))
        self.assertIn('P0: 1', body)
        self.assertEqual(meta['verdict'], 'changes')  # P0 forces blocking

    def test_valid_reviews_keep_existing_behavior(self):
        self.env()
        fake = FakeGitHub()
        error, _ = self.run_publish(fake, review_json('pass', []))
        self.assertIsNone(error)
        self.assertEqual(fake.posts_to('statuses/' + SHA)[0]['state'], 'success')
        fake = FakeGitHub()
        error, _ = self.run_publish(fake, review_json('changes', [finding('P1')]))
        self.assertIsNone(error)
        self.assertEqual(fake.posts_to('pulls/1880/reviews')[0]['event'], 'REQUEST_CHANGES')
        self.assertEqual(fake.posts_to('statuses/' + SHA)[0]['state'], 'failure')

    def test_trusted_validate_gate_is_read_only_and_marked(self):
        self.env()
        fake = FakeGitHub()
        error, logged = self.run_validate(fake, review_json('pass', []))
        self.assertIsNone(error)
        self.assertIn(review_schema.PASSED_MARKER, logged)
        error, logged = self.run_validate(fake, {'verdict': 'approve', 'summary': 'x',
                                                 'findings': []})
        self.assertEqual(error.code, 'unsupported_verdict')
        self.assertIn(review_schema.FAILURE_MARKER, logged)
        # The pre-write gate performs reads only; no write credential is ever used.
        self.assertEqual(fake.posts, [])

    def test_diagnosis_rejection_is_machine_readable(self):
        self.env(task=DIAGNOSIS_TASK)
        fake = FakeGitHub()
        error, logged = self.run_publish(fake, diagnosis_json(confidence='certain'))
        self.assertEqual(error.code, 'invalid_confidence')
        line = next(ln for ln in logged.splitlines() if review_schema.FAILURE_MARKER in ln)
        record = json.loads(line.split(' ', 1)[1])
        self.assertEqual(record['kind'], 'diagnosis')
        self.assertEqual(record['code'], 'invalid_confidence')
        self.assertEqual(fake.posts, [])

    def test_review_module_uses_the_shared_contract(self):
        # Prompt, worker and trusted host must not carry divergent validators.
        self.assertIs(review.validate_review, review_schema.validate_review)
        self.assertIs(review.validate_diagnosis, review_schema.validate_diagnosis)

    def run_cli(self, args):
        return subprocess.run([sys.executable, '-I', str(ROOT / 'automation/review_schema.py')]
                              + args, capture_output=True, text=True)

    def test_cli_validate_accepts_and_rejects(self):
        proc = self.run_cli(['validate', '--kind', 'review', '--path',
                             self.write(review_json('pass', []))])
        self.assertEqual(proc.returncode, 0)
        self.assertTrue(json.loads(proc.stdout)['valid'])
        proc = self.run_cli(['validate', '--kind', 'review', '--path',
                             self.write({'verdict': 'approve', 'summary': 'x', 'findings': []})])
        self.assertEqual(proc.returncode, review_schema.EXIT_INVALID)
        record = json.loads(proc.stdout)
        self.assertEqual(record['code'], 'unsupported_verdict')
        self.assertEqual(len(proc.stdout.splitlines()), 1)

    def test_cli_unusable_input_is_not_correctable(self):
        # Exit 3 keeps a broken file out of the bounded correction loop.
        handle = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
        handle.write('not json at all')
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        proc = self.run_cli(['validate', '--kind', 'review', '--path', handle.name])
        self.assertEqual(proc.returncode, review_schema.EXIT_ERROR)

    def test_cli_preview_is_sanitized_single_line(self):
        hostile = {'verdict': 'approve',
                   'summary': '::error::pwn @evil\n' + 'a' * 5000, 'findings': []}
        proc = self.run_cli(['validate', '--kind', 'review', '--path', self.write(hostile)])
        record = json.loads(proc.stdout)
        self.assertNotIn('@evil', record['preview'])
        self.assertNotIn('\n', record['preview'])
        self.assertLessEqual(len(record['preview']), review_schema.MAX_PREVIEW)

    def test_correction_instructions_preserve_findings_and_forbid_invention(self):
        text = review_schema.correction_instructions(
            'review', {'valid': False, 'code': 'unsupported_verdict', 'field': 'verdict'})
        self.assertIn('Preserve every finding', text)
        self.assertIn('never invent', text.lower())
        self.assertIn('approve', text)
        self.assertIn('unsupported_verdict', text)
        self.assertIn(str(review_schema.SCHEMA_VERSION), text)
        for verdict in review_schema.VERDICTS:
            self.assertIn(verdict, text)

    def test_correction_instructions_cover_diagnosis_schema(self):
        text = review_schema.correction_instructions('diagnosis', None)
        for token in ('root_cause', 'plan', 'confidence'):
            self.assertIn(token, text)
        with self.assertRaises(review_schema.ValidationFailure):
            review_schema.correction_instructions('nonsense', None)

    def test_prompt_declares_the_shared_schema_version(self):
        for name in ('prompts/review-v1.md', 'prompts/diagnosis-v1.md'):
            text = (ROOT / name).read_text()
            self.assertIn(f'Output schema version {review_schema.SCHEMA_VERSION}', text)
        self.assertIn('approve', (ROOT / 'prompts/review-v1.md').read_text())

    def test_worker_validates_with_bounded_corrections_and_no_write_credentials(self):
        text = (ROOT / '.github/workflows/review.yml').read_text()
        for required in ('review-schema-', 'review_schema.py', 'correction-instructions',
                         'AGENT_REVIEW_CORRECTIONS', 'corrections <= 2', 'exit 76'):
            self.assertIn(required, text)
        work = yaml.safe_load(text)['jobs']['work']
        self.assertNotIn('secrets', work)
        for step in work['steps']:
            self.assertNotIn('create-github-app-token', str(step.get('uses', '')))
            self.assertNotIn('secrets.', json.dumps(step))


class ThreadResolutionTests(unittest.TestCase):
    """Native thread mutation is gated by independent, exact-head verification."""

    env = PublicationTests.env
    write_review = PublicationTests.write_review
    publish = PublicationTests.publish

    TASK = dict(REVIEW_TASK, sha=SHA2, cycles=1)
    RID = 4_900_000_001
    CID = 5_000_000_001

    @staticmethod
    def thread(thread_id='PRRT_fixed', rid=RID, cid=CID, **overrides):
        return dict(id=thread_id, isResolved=False, isOutdated=True, viewerCanResolve=True,
                    path='backend/mrmap/views.py', line=None, originalLine=42,
                    comments={'nodes': [{'id': 'PRRC_root', 'fullDatabaseId': str(cid),
                                         'body': 'Fix the permission check.',
                                         'updatedAt': '2026-12-18T10:00:00Z',
                                         'author': {'login': 'jokiefer'},
                                         'pullRequestReview': {'fullDatabaseId': str(rid)}}],
                              'pageInfo': {'hasNextPage': False}}) | overrides

    class GitHub(FakeGitHub):
        def __init__(self, threads, **kwargs):
            super().__init__(**kwargs)
            self.threads = threads
            self.commits = []
            self.mutations = []
            self.pages = []
            self.after_review = lambda: None
            self.reject_mutation = False

        def api(self, path, data=None, **kwargs):
            if path == '/graphql':
                if 'resolveReviewThread' in data['query']:
                    thread_id = data['variables']['id']
                    self.mutations.append(thread_id)
                    if self.reject_mutation:
                        return {'errors': [{'message': 'denied'}], 'data': None}
                    thread = next(t for t in self.threads if t['id'] == thread_id)
                    thread['isResolved'] = True
                    return {'data': {'resolveReviewThread': {'thread': {
                        'id': thread_id, 'isResolved': True}}}}
                self.assert_query(data)
                cursor = data['variables']['cursor']
                self.pages.append(cursor)
                # Two pages when there are at least two threads.
                nodes = self.threads[:1] if cursor is None else self.threads[1:]
                more = len(self.threads) > 1 and cursor is None
                return {'data': {'repository': {'pullRequest': {
                    'headRefOid': self.pr['head']['sha'], 'state': self.pr['state'].upper(),
                    'isDraft': self.pr['draft'], 'reviewThreads': {
                        'nodes': nodes, 'pageInfo': {'hasNextPage': more,
                                                    'endCursor': 'next' if more else None}}}}}}
            if path.split('?')[0] == 'pulls/1880/commits':
                return self.commits
            result = super().api(path, data, **kwargs)
            if path == 'pulls/1880/reviews' and data:
                self.after_review()
            return result

        @staticmethod
        def assert_query(data):
            assert 'fullDatabaseId' in data['query']
            assert data['variables']['pr'] == 1880

    def fake(self, threads=None, *, author='jokiefer', repaired=True):
        prior = bot_review(sha=SHA, review_id=self.RID)
        prior['user'] = {'login': author}
        fake = self.GitHub(threads if threads is not None else [self.thread()],
                           pr=pr_fixture(sha=SHA2), reviews=[prior])
        if repaired:
            fake.commits = [{'commit': {'message': f'fix: permission\n\nMrMap-Review: {self.RID}'}}]
        return fake

    def setUp(self):
        self.env(TASK=json.dumps(self.TASK), AGENT_REVIEW_APPROVE='false')
        allowlist = patch.object(agent, 'REVIEWERS', {'jokiefer'})
        allowlist.start()
        self.addCleanup(allowlist.stop)

    def proof(self, fake, thread_id='PRRT_fixed'):
        with patch.object(review, 'api', fake.api):
            context = review.resolution_candidates(self.TASK)[thread_id][0]
        return {'thread_id': thread_id, 'snapshot': context['snapshot'],
                'evidence': 'views.py:42 enforces object permission; test_permission rejects foreign objects.'}

    def publish_proof(self, fake, entries, findings=None):
        data = review_json('pass' if not findings else 'changes', findings or [])
        data['resolved_threads'] = entries
        self.publish(fake, data)

    def test_only_explicit_verified_thread_resolves_after_formal_review(self):
        fake = self.fake([self.thread(), self.thread('PRRT_other', cid=self.CID+1)])
        entry = self.proof(fake)
        self.publish_proof(fake, [entry])
        self.assertEqual(fake.mutations, ['PRRT_fixed'])
        self.assertTrue(fake.threads[0]['isResolved'])
        self.assertFalse(fake.threads[1]['isResolved'])
        self.assertIn('next', fake.pages)
        posted = fake.posts_to('pulls/1880/reviews')
        self.assertEqual(posted[0]['event'], 'COMMENT')
        self.assertIn(entry['evidence'], posted[0]['body'])
        self.assertEqual(fake.posts_to('statuses/' + SHA2)[0]['state'], 'success')

    def test_no_proof_no_resolution_even_with_green_review(self):
        fake = self.fake()
        self.publish_proof(fake, [])
        self.assertEqual(fake.mutations, [])

    def test_unhandled_untrusted_and_unknown_threads_are_never_resolved(self):
        for fake in (self.fake(repaired=False), self.fake(author='stranger'),
                     self.fake([self.thread('PRRT_other')])):
            self.publish_proof(fake, [{'thread_id': 'PRRT_fixed', 'snapshot': 'a'*64, 'evidence': 'fixed'}])
            self.assertEqual(fake.mutations, [])

    def test_new_reply_or_new_head_or_revoked_approval_after_review_blocks_mutation(self):
        for change in ('reply', 'head', 'pause'):
            with self.subTest(change=change):
                fake = self.fake()
                entry = self.proof(fake)
                def modify():
                    if change == 'reply':
                        fake.threads[0]['comments']['nodes'].append(
                            {'id': 'PRRC_reply', 'body': 'Still broken', 'updatedAt': '2026-12-26T00:00:00Z'})
                    elif change == 'head':
                        fake.pr['head']['sha'] = 'c'*40
                    else:
                        fake.issue = issue_fixture(labels=(agent.APPROVED, agent.PAUSED))
                fake.after_review = modify
                self.publish_proof(fake, [entry])
                self.assertEqual(fake.mutations, [])

    def test_outdated_and_incomplete_threads_not_implicitly_resolved(self):
        fake = self.fake()
        entry = self.proof(fake)
        fake.threads[0]['comments']['pageInfo']['hasNextPage'] = True
        self.publish_proof(fake, [entry])
        self.assertEqual(fake.mutations, [])

    def test_partial_review_can_resolve_fixed_thread_but_preserves_new_blocker(self):
        fake = self.fake()
        entry = self.proof(fake)
        self.publish_proof(fake, [entry], [finding('P1', path='other.py')])
        self.assertEqual(fake.mutations, ['PRRT_fixed'])
        self.assertEqual(fake.posts_to('pulls/1880/reviews')[0]['event'], 'REQUEST_CHANGES')
        self.assertEqual(fake.posts_to('statuses/' + SHA2)[0]['state'], 'failure')

    def test_repeated_fingerprint_cannot_be_resolved_even_if_report_claims_fixed(self):
        fake = self.fake(author=review.review_bot())
        fp = review.fingerprint(finding())
        fake.threads[0]['comments']['nodes'][0]['body'] += f'\n<!-- MrMap-Finding: {fp} -->'
        self.publish_proof(fake, [self.proof(fake)], [finding()])
        self.assertEqual(fake.mutations, [])

    def test_native_mutation_failure_is_loud_and_not_replayed(self):
        fake = self.fake()
        fake.reject_mutation = True
        with self.assertRaisesRegex(RuntimeError, 'GraphQL review thread operation failed'):
            self.publish_proof(fake, [self.proof(fake)])
        self.assertEqual(fake.mutations, ['PRRT_fixed'])
        self.assertFalse(fake.threads[0]['isResolved'])
        self.assertEqual(fake.posts_to('statuses/' + SHA2), [])

    def test_already_resolved_and_no_permission_are_left_untouched(self):
        for field in ('isResolved', 'viewerCanResolve'):
            fake = self.fake()
            entry = self.proof(fake)
            fake.threads[0][field] = field == 'isResolved'
            self.publish_proof(fake, [entry])
            self.assertEqual(fake.mutations, [])

    def test_resolved_finding_does_not_hide_regression(self):
        fake = self.fake([self.thread(isResolved=True)], author=review.review_bot())
        fp = review.fingerprint(finding())
        fake.comments = [{'id': self.CID, 'user': {'login': review.review_bot()},
                          'body': f'<!-- MrMap-Finding: {fp} -->', 'in_reply_to_id': None}]
        self.publish_proof(fake, [], [finding()])
        self.assertIn('comments', fake.posts_to('pulls/1880/reviews')[0])

    def test_bad_resolution_schema_is_rejected(self):
        good = {'thread_id': 'PRRT_fixed', 'snapshot': 'a'*64, 'evidence': 'code and test'}
        for entries in ({}, [dict(good, evidence='')], [dict(good, snapshot='wrong')], [good, good]):
            with self.subTest(entries=entries), self.assertRaises(review_schema.ValidationFailure):
                review_schema.validate_review(dict(review_json('pass', []), resolved_threads=entries), set())


class DiagnosisTests(unittest.TestCase):
    def env(self, **overrides):
        patcher = patch.dict(os.environ, {**ENV, 'TASK': json.dumps(DIAGNOSIS_TASK),
                                          'WORK_RESULT': 'success', **overrides})
        patcher.start()
        self.addCleanup(patcher.stop)

    def candidate(self, **kwargs):
        fake = FakeGitHub(**kwargs)
        with patch.dict(os.environ, ENV), patch.object(review, 'api', fake.api):
            return review.candidate(1880), fake

    def publish(self, fake, data):
        handle = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
        json.dump(data, handle)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        with patch.dict(os.environ, {'REVIEW_JSON': handle.name}), \
                patch.object(review, 'api', fake.api), patch.object(agent, 'api', fake.api):
            review.publish(1880)

    def test_pending_request_diagnoses_even_with_red_ci(self):
        self.env()
        # Red CI is frequently the diagnosis subject; the CI gate must not hide it.
        task, _ = self.candidate(runs=[ci_run('failure')],
                                 issue_comments=[diagnosis_request_comment()])
        self.assertEqual(task['kind'], 'diagnosis')

    def test_human_pause_never_opens_the_diagnosis_door(self):
        self.env()
        task, _ = self.candidate(issue=issue_fixture(labels=('agent: approved', 'agent: paused')),
                                 issue_comments=[diagnosis_request_comment()])
        self.assertIsNone(task)

    def test_automated_pause_opens_only_the_diagnosis_door(self):
        self.env()
        paused = issue_fixture(labels=('agent: approved', 'agent: paused'))
        task, _ = self.candidate(issue=paused, runs=[ci_run('failure')],
                                 issue_comments=[automated_pause_comment(),
                                                 diagnosis_request_comment()])
        self.assertEqual(task['kind'], 'diagnosis')
        # Without a pending request even the automated pause keeps everything closed.
        task, _ = self.candidate(issue=paused, issue_comments=[automated_pause_comment()])
        self.assertIsNone(task)

    def test_approval_revocation_blocks_even_automated_pause(self):
        # GitHub's POST labels is additive; missing approval is revocation,
        # not evidence that the reviewer removed it.
        self.env()
        paused = issue_fixture(labels=('agent: paused',))
        task, _ = self.candidate(issue=paused, runs=[ci_run('failure')],
                                 issue_comments=[automated_pause_comment(),
                                                 diagnosis_request_comment()])
        self.assertIsNone(task)
        # A plain unapproved, unpaused issue is still rejected.
        task, _ = self.candidate(issue=issue_fixture(labels=()),
                                 issue_comments=[diagnosis_request_comment()])
        self.assertIsNone(task)

    def test_published_plan_answers_the_request(self):
        self.env()
        task, _ = self.candidate(issue_comments=[diagnosis_request_comment(),
                                                diagnosis_plan_comment()])
        self.assertEqual(task['kind'], 'review')
        # While the head is red only the review-gated path would be blocked.
        task, _ = self.candidate(runs=[ci_run('failure')],
                                 issue_comments=[diagnosis_request_comment(),
                                                 diagnosis_plan_comment()])
        self.assertIsNone(task)

    def test_forged_markers_cannot_authorize_diagnosis_or_extra_review(self):
        self.env()
        forged = dict(diagnosis_request_comment(), user={'login': 'external'})
        task, _ = self.candidate(runs=[ci_run('failure')], issue_comments=[forged])
        self.assertIsNone(task)
        forged = dict(diagnosis_plan_comment(), user={'login': 'external'})
        task, _ = self.candidate(runs=[ci_run('failure')], issue_comments=[diagnosis_request_comment(), forged])
        self.assertEqual(task['kind'], 'diagnosis')

    def test_human_repause_overrides_old_automated_pause_marker(self):
        self.env()
        paused = issue_fixture(labels=(agent.APPROVED, agent.PAUSED))
        event = {'event': 'labeled', 'label': {'name': agent.PAUSED},
                 'actor': {'login': 'maintainer'}, 'created_at': '2026-12-20T10:02:00Z'}
        task, _ = self.candidate(issue=paused, issue_comments=[automated_pause_comment(),
                                 diagnosis_request_comment()], events=[event])
        self.assertIsNone(task)

    def test_diagnosis_plan_reopens_one_normal_review_on_green_unreviewed_head(self):
        self.env()
        marked = [bot_review(sha=SHA[:39] + c, review_id=500 + i) for i, c in enumerate('abc')]
        comments = [diagnosis_request_comment(sha=SHA2), diagnosis_plan_comment(sha=SHA2)]
        task, _ = self.candidate(pr=pr_fixture(sha=SHA2), reviews=marked, issue_comments=comments)
        self.assertEqual(task['kind'], 'review')
        task, _ = self.candidate(pr=pr_fixture(sha=SHA2), reviews=marked,
                                 issue_comments=comments, runs=[ci_run('failure')])
        self.assertIsNone(task)
        task, _ = self.candidate(pr=pr_fixture(sha=SHA2), reviews=marked + [bot_review(sha=SHA2)],
                                 issue_comments=comments)
        self.assertIsNone(task)

    def test_diagnosis_budget_is_bounded(self):
        self.env()
        old = issue_comments = [diagnosis_request_comment(),
                                diagnosis_plan_comment(sha='c' * 40),
                                diagnosis_plan_comment(sha='d' * 40)]
        task, _ = self.candidate(runs=[ci_run('failure')], issue_comments=old)
        self.assertIsNone(task)

    def test_budget_exhaustion_over_an_unreviewed_head_requests_diagnosis(self):
        # Production case #1537: three reviews passed their budget, a later head
        # stayed unreviewed forever. Now the stall leaves a visible request.
        self.env()
        marked = [bot_review(sha=SHA[:39] + c, review_id=500 + i) for i, c in enumerate('abc')]
        fake = FakeGitHub(pr=pr_fixture(sha=SHA2), reviews=marked)
        with patch.dict(os.environ, ENV), patch.object(review, 'api', fake.api):
            self.assertIsNone(review.candidate(1880))
        bodies = [data['body'] for path, data in fake.posts if path == 'issues/1900/comments']
        self.assertIn(f'<!-- mrmap-diagnosis-request 1880 {SHA2} -->', ''.join(bodies))
        # Beyond the per-PR plan cap no new request goes out, but the loop must
        # not stall invisibly either: the issue pauses with a readable reason.
        fake = FakeGitHub(pr=pr_fixture(sha=SHA2), reviews=marked,
                          issue_comments=[diagnosis_plan_comment(sha='c' * 40),
                                          diagnosis_plan_comment(sha='d' * 40)])
        with patch.dict(os.environ, ENV), patch.object(review, 'api', fake.api), \
             patch.object(agent, 'api', fake.api):
            self.assertIsNone(review.candidate(1880))
        bodies = ''.join(data['body'] for path, data in fake.posts if path.endswith('/comments'))
        self.assertNotIn('mrmap-diagnosis-request', bodies)
        self.assertIn('exhausted', bodies)
        self.assertIn({'labels': ['agent: review failed']}, fake.posts_to('issues/1900/labels'))
        self.assertIn({'labels': [agent.PAUSED]}, fake.posts_to('issues/1900/labels'))

    def test_missed_request_is_recreated_from_native_stalled_review(self):
        self.env()
        marked = [bot_review(sha=SHA[:39] + c, review_id=500 + i) for i, c in enumerate('bc')]
        marked.append(bot_review(sha=SHA, review_id=502))
        task, fake = self.candidate(reviews=marked)
        self.assertIsNone(task)
        self.assertIn('mrmap-diagnosis-request', fake.posts_to('issues/1900/comments')[0]['body'])

    def test_diagnosis_dispatch_is_identifiable_and_typed(self):
        self.env()
        task = dict(REVIEW_TASK, kind='diagnosis')
        key = review.candidate_key(task)
        self.assertNotEqual(key, review.candidate_key(REVIEW_TASK))
        title = f'Diagnose PR #1880 [{key}] issue #1900 retry=0'
        self.assertEqual(review.worker_identity({'display_title': title}), (1880, key, 1900, 0))
        calls = []

        def controller(path, data=None, *, pages=False):
            calls.append((path, data))
            if path.endswith('/dispatches'):
                return {'workflow_run_id': 77}
            return {'workflow_runs': [{'id': 77, 'display_title': title, 'head_branch': 'main'}]}

        with patch.object(agent, 'controller_api', side_effect=controller):
            self.assertEqual(review.dispatch_one(task, 0), 77)
        dispatch = next(data for path, data in calls if path.endswith('/dispatches'))
        self.assertEqual(dispatch['inputs']['kind'], 'diagnosis')

    def test_validate_diagnosis_accepts_a_bounded_grounded_plan(self):
        diagnosis = review.validate_diagnosis(diagnosis_json())
        self.assertEqual(diagnosis['confidence'], 'medium')
        self.assertEqual(len(diagnosis['plan']), 1)

    def test_validate_diagnosis_fails_closed(self):
        broken = [{}, {'root_cause': 'x', 'plan': [], 'confidence': 'low'},
                  {'root_cause': 'x', 'plan': [{'action': 'a', 'evidence': 'b'}] * 4, 'confidence': 'low'},
                  {'root_cause': 'x', 'plan': [{'action': 'a'}], 'confidence': 'low'},
                  {'root_cause': '   ', 'plan': [{'action': 'a', 'evidence': 'b'}], 'confidence': 'low'},
                  diagnosis_json(confidence='definitely'),
                  'not a dict']
        for data in broken:
            with self.subTest(data=data), self.assertRaises(ValueError):
                review.validate_diagnosis(data)

    def test_diagnosis_is_published_as_a_marker_tagged_issue_comment(self):
        self.env()
        fake = FakeGitHub(runs=[ci_run('failure')],
                          issue=issue_fixture(labels=('agent: approved', 'agent: paused')),
                          issue_comments=[automated_pause_comment()])
        self.publish(fake, diagnosis_json(root_cause='@admin: runner network flaked.'))
        posted = fake.posts_to('issues/1900/comments')
        self.assertEqual(len(posted), 1)
        body = posted[0]['body']
        self.assertIn('<!-- mrmap-diagnosis 1880 ' + SHA + ' ' + review.candidate_key(DIAGNOSIS_TASK) + ' -->', body)
        self.assertIn('Root cause', body)
        # Mentions in model output must never ping a human.
        self.assertNotIn('@admin', body)
        self.assertIn('@\u200badmin', body)
        self.assertEqual(fake.posts_to('pulls/1880/reviews'), [])
        self.assertEqual(fake.posts_to(f'statuses/{SHA}'), [])

    def test_duplicate_diagnosis_at_the_same_head_is_discarded(self):
        self.env()
        fake = FakeGitHub(runs=[ci_run('failure')],
                          issue=issue_fixture(labels=('agent: approved', 'agent: paused')),
                          issue_comments=[automated_pause_comment(), diagnosis_plan_comment()])
        self.publish(fake, diagnosis_json())
        self.assertEqual(fake.posts_to('issues/1900/comments'), [])

    def test_paused_issue_discards_a_diagnosis_without_its_automated_marker(self):
        self.env()
        fake = FakeGitHub(runs=[ci_run('failure')],
                          issue=issue_fixture(labels=('agent: approved', 'agent: paused')),
                          issue_comments=[automated_pause_comment(sha='c' * 40),
                                          diagnosis_request_comment()])
        self.publish(fake, diagnosis_json())
        self.assertEqual(fake.posts_to('issues/1900/comments'), [])

    def test_failed_diagnosis_run_publishes_nothing(self):
        self.env(WORK_RESULT='failure')
        fake = FakeGitHub(runs=[ci_run('failure')],
                          issue=issue_fixture(labels=('agent: approved', 'agent: paused')),
                          issue_comments=[automated_pause_comment()])
        self.publish(fake, diagnosis_json())
        self.assertEqual(fake.posts_to('issues/1900/comments'), [])
        self.assertEqual(fake.posts_to(f'statuses/{SHA}'), [])

    def test_invalid_diagnosis_output_is_rejected_fail_closed(self):
        self.env()
        fake = FakeGitHub(runs=[ci_run('failure')],
                          issue=issue_fixture(labels=('agent: approved', 'agent: paused')),
                          issue_comments=[automated_pause_comment()])
        with self.assertRaises(ValueError):
            self.publish(fake, diagnosis_json(confidence='definitely'))
        self.assertEqual(fake.posts_to('issues/1900/comments'), [])

    def publish_review(self, fake, data, task=REVIEW_TASK):
        handle = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
        json.dump(data, handle)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        with patch.dict(os.environ, {**ENV, 'TASK': json.dumps(task), 'WORK_RESULT': 'success',
                                     'REVIEW_JSON': handle.name}), \
                patch.object(review, 'api', fake.api), patch.object(agent, 'api', fake.api):
            review.publish(1880)

    def test_repeated_findings_hold_and_request_a_diagnosis(self):
        self.env()
        fp = review.fingerprint({**finding(), 'fingerprint': None})
        fake = FakeGitHub(reviews=[bot_review(sha=SHA[:39] + '0', fingerprints=[fp])])
        self.publish_review(fake, review_json())
        self.assertEqual(len(fake.posts_to('pulls/1880/reviews')), 1)
        self.assertEqual(fake.posts_to('issues/1900/labels'), [])
        bodies = [data['body'] for path, data in fake.posts if path == 'issues/1900/comments']
        self.assertIn(f'<!-- mrmap-diagnosis-request 1880 {SHA} -->', ''.join(bodies))

    def test_exhausted_review_cycles_request_a_diagnosis(self):
        self.env()
        fake = FakeGitHub()
        self.publish_review(fake, review_json(), task=dict(REVIEW_TASK, cycles=2))
        bodies = [data['body'] for path, data in fake.posts if path == 'issues/1900/comments']
        self.assertIn(f'<!-- mrmap-diagnosis-request 1880 {SHA} -->', ''.join(bodies))

    def test_diagnosis_includes_failed_ci_evidence_without_printing_it(self):
        from subprocess import CompletedProcess, TimeoutExpired
        failure = ci_run('failure')
        with patch.object(review.subprocess, 'run', return_value=CompletedProcess([], 0, 'test_extent FAILED', '')) as log:
            self.assertIn('test_extent FAILED', review.diagnosis_ci_evidence([failure, ci_run()]))
            log.assert_called_once()
            self.assertIn('--log-failed', log.call_args.args[0])
        with patch.object(review.subprocess, 'run', side_effect=TimeoutExpired('gh', 90)):
            self.assertIn('unavailable', review.diagnosis_ci_evidence([failure]))

    def test_diagnosis_prompt_and_workflow_are_contracted(self):
        text = (ROOT / 'prompts/diagnosis-v1.md').read_text(encoding='utf-8')
        for required in ('root_cause', 'plan', 'evidence', 'confidence', 'untrusted',
                         'at most three', 'one JSON object', 'REVIEW_OUTPUT', 'only file you may write'):
            self.assertIn(required, text)
        wrapper = yaml.safe_load((ROOT / '.github/workflows/review-work.yml').read_text())
        triggers = wrapper[True] if True in wrapper else wrapper['on']
        for trigger in ('workflow_dispatch', 'workflow_call'):
            self.assertEqual(triggers[trigger]['inputs']['kind']['default'], 'review')
        self.assertIn("inputs.kind == 'diagnosis' && 'Diagnose' || 'Review'", wrapper['run-name'])


class DiagnosisCoverageEvidenceTests(unittest.TestCase):
    def test_exact_gate_passes_measured_artifact_to_diagnosis(self):
        head = 'a' * 40
        task = {'pr': 8, 'sha': head}
        run = {'id': 42, 'head_sha': head, 'name': 'Quality Assurance',
               'event': 'pull_request', 'status': 'completed', 'conclusion': 'failure'}
        gate = json.dumps({'kind': 'gate', 'status': 'ERROR', 'conditions': [
            {'metricKey': 'new_coverage', 'status': 'ERROR', 'actualValue': '67.9', 'errorThreshold': '80'}]})
        scope = json.dumps({'kind': 'scope', 'pr': '8', 'expectedHead': head, 'total': 0, 'returned': 0})
        with patch.object(review.agent, 'sonar_diagnostics', return_value=gate + '\n' + scope), \
                patch('coverage_evidence.collect', return_value='{"files":[]}') as collect:
            hint = review.diagnosis_coverage_evidence(task, [run])
        self.assertIn('NOT Sonar new-code attribution', hint)
        self.assertIn('{"files":[]}', hint)
        collect.assert_called_once_with(review.api, 42, 8, head)

    def test_missing_or_unrelated_evidence_does_not_invent_plan_data(self):
        head = 'a' * 40
        task = {'pr': 8, 'sha': head}
        run = {'id': 42, 'head_sha': head, 'name': 'Quality Assurance',
               'event': 'pull_request', 'status': 'completed', 'conclusion': 'failure'}
        with patch.object(review.agent, 'sonar_diagnostics', return_value=''), \
                patch('coverage_evidence.collect') as collect:
            self.assertEqual(review.diagnosis_coverage_evidence(task, [run]), '')
            self.assertEqual(review.diagnosis_coverage_evidence(task, [{**run, 'head_sha': 'b' * 40}]), '')
            collect.assert_not_called()


class CorrectionHandoverTests(unittest.TestCase):
    def test_reviewer_changes_requested_creates_a_build_correction_task(self):
        reviews = [bot_review(sha=SHA)]
        with patch.object(agent, 'REVIEWERS', {'mrmap-review-bot[bot]'}):
            ids = agent.review_ids(reviews, 'initial commit\n')
            self.assertEqual(ids, [501])
            handled = 'commit\nMrMap-Review: 501\n'
            self.assertEqual(agent.review_ids(reviews, handled), [])


class StatusAndDashboardTests(unittest.TestCase):
    def test_review_state_is_derived_from_native_reviews(self):
        identity = patch.dict(os.environ, {'AGENT_REVIEW_BOT_LOGIN': 'mrmap-review-bot[bot]'})
        identity.start()
        self.addCleanup(identity.stop)
        with patch.object(status_module, 'task_branch', return_value='agent/issue-1900'), \
                patch.object(status_module, 'permitted_pr', return_value=True), \
                patch.object(status_module, 'gh', side_effect=[
                    [pr_fixture()], [{'context': 'other', 'state': 'success'}]]), \
                patch.object(status_module, 'rest_pages', return_value=[bot_review(sha=SHA)]):
            self.assertEqual(status_module.review_state(1900), 'changes requested')
        with patch.object(status_module, 'task_branch', return_value='agent/issue-1900'), \
                patch.object(status_module, 'permitted_pr', return_value=True), \
                patch.object(status_module, 'gh', return_value=[pr_fixture()]), \
                patch.object(status_module, 'rest_pages', return_value=[
                    bot_review(sha=SHA, state='COMMENTED')]):
            self.assertEqual(status_module.review_state(1900), 'ready for human review')
        with patch.object(status_module, 'task_branch', return_value='agent/issue-1900'), \
                patch.object(status_module, 'permitted_pr', return_value=True), \
                patch.object(status_module, 'gh', side_effect=[
                    [pr_fixture(sha=SHA2)], [{'context': 'MrMap Technical Review', 'state': 'failure'}]]), \
                patch.object(status_module, 'rest_pages', return_value=[bot_review(sha=SHA)]):
            self.assertEqual(status_module.review_state(1900), 'review failed')

    def test_dashboard_lists_active_reviews_without_trusting_titles(self):
        record = {'id': 301, 'status': 'in_progress',
                  'display_title': f'Review PR #1880 [{KEY64}] issue #1900 retry=0'}
        job = {'id': 42, 'name': 'work', 'status': 'in_progress',
               'runner_name': 'mrmap-runner-docker-0123456789ab', 'steps': [], 'started_at': None}
        rows = dashboard.review_rows([(record, [job])])
        self.assertEqual(len(rows), 1)
        pr, number, phase, runner, _, _ = rows[0]
        self.assertEqual((pr, number), (1880, 1900))
        self.assertEqual(phase, 'working')
        self.assertEqual(runner, 'mrmap-runner-docker-0123456789ab')
        hostile = {'id': 302, 'status': 'in_progress',
                   'display_title': 'Review PR #1 [x] issue #2 retry=0 |evil|'}
        self.assertEqual(dashboard.review_rows([(hostile, [])]), [])


class WorkflowContractTests(unittest.TestCase):
    def data(self, name):
        return yaml.safe_load((ROOT / '.github/workflows' / name).read_text())

    def test_delegated_review_job_has_no_credentials_and_trusted_jobs_are_fenced(self):
        task = self.data('review.yml')
        wrapper = self.data('review-work.yml')
        work = task['jobs']['work']
        self.assertEqual(work['permissions'], {})
        self.assertNotIn('environment', work)
        self.assertEqual(work['runs-on']['group'], 'mrmap-production')
        work_text = json.dumps(work)
        self.assertNotIn('create-github-app-token', work_text)
        self.assertNotIn('secrets.', work_text)
        self.assertIn('/opt/mrmap-security/publication.py scan', work_text)
        self.assertIn('git status --porcelain', work_text)
        self.assertIn('gh auth token', work_text)
        for name in ('prepare', 'validate', 'publish'):
            job = task['jobs'][name]
            self.assertEqual(job['environment'], 'agent-github')
            self.assertEqual(job['runs-on'], 'ubuntu-latest')
            self.assertIn('secrets.APP_REVIEW_PRIVATE_KEY', json.dumps(job))
        self.assertTrue(task['concurrency']['group'].startswith('mrmap-pr-review-'))
        self.assertFalse(task['concurrency']['cancel-in-progress'])
        self.assertIn("vars.AGENT_REVIEW_ENABLED == 'true'", task['jobs']['prepare']['if'])
        self.assertIn("vars.AGENT_ENABLED == 'true'", task['jobs']['prepare']['if'])
        self.assertNotIn('actions: write', json.dumps(wrapper['jobs']['review'].get('permissions', {})))
        self.assertIn('run-name', wrapper)

    def test_reviewer_never_gets_write_or_merge_paths(self):
        task = self.data('review.yml')

        def tokens(job):
            return [s['with'] for s in task['jobs'][job]['steps']
                    if 'create-github-app-token' in str(s.get('uses', ''))]

        prepare = tokens('prepare')[0]
        self.assertEqual(prepare['permission-pull-requests'], 'read')
        self.assertEqual(prepare['permission-issues'], 'read')
        self.assertEqual(prepare['permission-contents'], 'read')
        self.assertNotIn('write', prepare.values())
        # #84/#87: validation is its own job with a strictly read-only
        # identity; only the separate publish job may write, and it runs
        # only after validation succeeded.
        validate_tokens = tokens('validate')
        self.assertEqual(len(validate_tokens), 1)
        validate_token = validate_tokens[0]
        self.assertEqual(validate_token['permission-pull-requests'], 'read')
        self.assertEqual(validate_token['permission-issues'], 'read')
        self.assertEqual(validate_token['permission-contents'], 'read')
        self.assertNotIn('write', validate_token.values())
        publish_tokens = tokens('publish')
        self.assertEqual(len(publish_tokens), 1)
        publish = publish_tokens[0]
        self.assertEqual(publish['permission-pull-requests'], 'write')
        self.assertEqual(publish['permission-statuses'], 'write')
        self.assertEqual(publish['permission-contents'], 'read')
        self.assertNotIn('validate', [s.get('name', '') for s in
                                      task['jobs']['publish']['steps']])
        self.assertNotIn('merge', json.dumps(task['jobs']['publish']['steps'][-1]).lower())

    def test_dispatcher_listens_to_review_runs_and_observers_poll(self):
        self.assertIn('MrMap Review task', (ROOT / '.github/workflows/agent.yml').read_text())
        for name in ('status.yml', 'dashboard.yml'):
            observer = (ROOT / '.github/workflows' / name).read_text()
            self.assertNotIn('workflow_run:', observer)
            self.assertIn('schedule:', observer)
        self.assertIn('python3 automation/review.py prepare', (ROOT / '.github/workflows/review.yml').read_text())
        self.assertIn('python3 automation/review.py publish', (ROOT / '.github/workflows/review.yml').read_text())
        self.assertIn('review-input-contract', (ROOT / '.github/workflows/controller-tests.yml').read_text())

    def test_review_lookups_use_the_bare_list_pagination_helper(self):
        # The reviews endpoint returns a bare JSON list; the GraphQL-style
        # pages() helper would index a list with a string key.
        for name in ('automation/status.py', 'automation/dashboard.py'):
            text = (ROOT / name).read_text()
            self.assertIn("rest_pages(f'repos/{REPO}/pulls/", text)
            self.assertNotIn("sorted(pages(f'repos/{REPO}/pulls/", text)
            self.assertNotIn("reviews = pages(f'repos/{REPO}/pulls/", text)

    def test_prompt_is_versioned_and_requires_structured_output(self):
        text = (ROOT / 'prompts/review-v1.md').read_text()
        for required in ('REVIEW_OUTPUT', 'verdict', 'P0', 'P3', 'AGENTS.md', 'JSON:API', 'OGC',
                         'ISO/IEC 25010', 'untrusted', 'Never modify'):
            self.assertIn(required, text)


class LifecycleSimulationTests(unittest.TestCase):
    """Reproducible end-to-end review-correction lifecycle against in-memory GitHub."""

    def test_full_cycle_build_review_correct_re_review_ready_for_human(self):
        env = patch.dict(os.environ, {**ENV, 'ADMISSION_KEY': '', 'AGENT_REVIEW_MAX_CYCLES': '3'})
        env.start()
        self.addCleanup(env.stop)
        gh = FakeGitHub()
        with patch.object(review, 'api', gh.api), patch.object(agent, 'api', gh.api):
            # 1. New PR with green CI becomes exactly one review candidate.
            task = review.candidate(1880)
            self.assertIsNotNone(task)
            self.assertEqual(review.candidate_key(task), review.candidate_key(dict(task)))
            # 2. Review finds a blocking defect; it is published as a formal review.
            data = review_json('changes', [finding('P1')])
            fp = review.fingerprint({**finding(), 'fingerprint': None})
            with patch.dict(os.environ, {'TASK': json.dumps(task), 'WORK_RESULT': 'success',
                                         'REVIEW_JSON': self.write(gh, data)}):
                review.publish(1880)
            first = gh.posts_to('pulls/1880/reviews')[0]
            self.assertEqual(first['event'], 'REQUEST_CHANGES')
            self.assertIn('MrMap-Review-Commit: ' + SHA, first['body'])
            # 3. The correction agent takes over the confirmed finding.
            gh.reviews.append({'id': 501, 'state': 'CHANGES_REQUESTED', 'commit_id': SHA,
                               'user': {'login': 'mrmap-review-bot[bot]'},
                               'body': first['body'], 'submitted_at': '2026-12-18T10:00:00Z'})
            gh.comments.append({'user': {'login': 'mrmap-review-bot[bot]'}, 'in_reply_to_id': None,
                                'path': 'backend/mrmap/views.py', 'line': 42,
                                'body': first['comments'][0]['body'] + '\n<!-- MrMap-Finding: ' + fp + ' -->'})
            with patch.object(agent, 'REVIEWERS', {'mrmap-review-bot[bot]'}):
                pending = agent.review_ids(gh.reviews, 'initial\n')
                self.assertEqual(len(pending), 1)
            # 4. The correction commit moves the head; the old review is stale.
            gh.pr = pr_fixture(sha=SHA2)
            again = review.candidate(1880)
            self.assertEqual(again['sha'], SHA2)
            self.assertEqual(again['cycles'], 1)
            # 5. Re-review passes; technical pass is visible but not a human approval.
            with patch.dict(os.environ, {'TASK': json.dumps(again), 'WORK_RESULT': 'success',
                                         'REVIEW_JSON': self.write(gh, review_json('pass', []))}):
                review.publish(1880)
            second = gh.posts_to('pulls/1880/reviews')[1]
            self.assertEqual(second['event'], 'COMMENT')
            self.assertIn('technical review passed', second['body'])
            self.assertIn('MrMap-Review-Commit: ' + SHA2, second['body'])
            gh.reviews.append({'id': 502, 'state': 'COMMENTED', 'commit_id': SHA2,
                               'user': {'login': 'mrmap-review-bot[bot]'},
                               'body': second['body'], 'submitted_at': '2026-12-18T11:00:00Z'})
            # 6. No further candidate exists for the reviewed head (loop guard).
            self.assertIsNone(review.candidate(1880))
            # 7. Human approval is still open: no automated APPROVE was ever posted.
            self.assertTrue(all(p['event'] != 'APPROVE' for p in gh.posts_to('pulls/1880/reviews')))

    @staticmethod
    def write(_gh, data):
        handle = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
        json.dump(data, handle)
        handle.close()
        return handle.name


class RecoveryContractTests(unittest.TestCase):
    """#87: a failed trusted validation with no publication is retryable on
    the same head; anything that may have written is never blindly replayed
    and is instead reconciled from native evidence, strictly read-only."""

    NOW = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)

    def run_record(self, run_number=1, conclusion='failure'):
        return {'id': 900 + run_number, 'run_number': run_number,
                'display_title': f'Review PR #1880 [{review.candidate_key(REVIEW_TASK)}] '
                                 f'issue #1900 retry=0',
                'status': 'completed', 'conclusion': conclusion,
                'updated_at': '2026-12-20T10:00:00Z'}

    def jobs(self, prepare='success', work='success', validate='success', publish='skipped'):
        return [{'name': f'review / {name}', 'conclusion': conclusion}
                for name, conclusion in (('prepare', prepare), ('work', work),
                                         ('validate', validate), ('publish', publish))]

    def retry(self, jobs, attempts=None):
        history = attempts or [self.run_record()]
        with patch.object(agent, 'worker_jobs', return_value=jobs), \
                patch.object(agent, 'RETRY_BACKOFF_MINUTES', 30):
            return review.retry_available(history, REVIEW_TASK, now=self.NOW)

    def test_failed_validation_without_publication_is_retryable(self):
        # The six production cases: validate rejected the result pre-write and
        # the publish job never ran. Same head, budget and fences still apply.
        self.assertTrue(self.retry(self.jobs(validate='failure')))

    def test_pre_write_failures_stay_retryable(self):
        self.assertTrue(self.retry(self.jobs(prepare='failure', work='skipped',
                                             validate='skipped')))
        self.assertTrue(self.retry(self.jobs(work='failure', validate='skipped')))
        # A certain failure-status publication for failed work keeps working.
        self.assertTrue(self.retry(self.jobs(work='failure', validate='skipped',
                                             publish='success')))

    def test_ambiguous_publication_is_never_blindly_retried(self):
        for publish in ('failure', 'cancelled', 'timed_out'):
            with self.subTest(publish=publish):
                self.assertFalse(self.retry(self.jobs(validate='failure', publish=publish)))
                self.assertFalse(self.retry(self.jobs(work='failure',
                                                      validate='skipped', publish=publish)))

    def test_missing_job_evidence_never_enables_a_retry(self):
        for jobs in ([], None):
            with self.subTest(jobs=jobs), \
                    patch.object(agent, 'worker_jobs', return_value=jobs):
                self.assertFalse(review.retry_available([self.run_record()],
                                                        REVIEW_TASK, now=self.NOW))

    def test_retry_budget_and_head_fence_survive_the_validation_path(self):
        attempts = [dict(self.run_record(n), run_number=n) for n in (1, 2, 3)]
        self.assertFalse(self.retry(self.jobs(validate='failure'), attempts=attempts))
        # A different head is a different candidate: the failed run must not
        # block it, which the identity filter in retry_available guarantees.
        other = dict(REVIEW_TASK, sha='c' * 40)
        with patch.object(agent, 'worker_jobs', return_value=self.jobs(validate='failure')):
            self.assertFalse(review.retry_available([self.run_record()], other, now=self.NOW))

    def reconcile(self, fake, run=None):
        with patch.dict(os.environ, ENV), patch('sys.stdout', new_callable=io.StringIO) as out:
            report = review.reconcile(run or self.run_record(), REVIEW_TASK, github=fake.api)
        return report, out.getvalue()

    def our_status(self, state='failure'):
        return {'context': review.STATUS_CONTEXT, 'state': state,
                'target_url': f'https://github.com/{agent.CONTROLLER}/actions/runs/901/job/1'}

    def test_reconcile_published_is_read_only(self):
        fake = FakeGitHub(reviews=[bot_review()], statuses=[self.our_status()])
        report, logged = self.reconcile(fake)
        self.assertEqual(report['outcome'], 'published')
        self.assertEqual(report['native_review'], 'CHANGES_REQUESTED')
        self.assertEqual(report['technical_status'], 'failure')
        self.assertEqual(report['pr'], 1880)
        self.assertEqual(report['run'], 901)
        self.assertIn('MrMap-Review-Reconcile', logged)
        self.assertEqual(fake.posts, [])  # reconciliation never writes

    def test_reconcile_review_without_status(self):
        fake = FakeGitHub(reviews=[bot_review()])
        report, _ = self.reconcile(fake)
        self.assertEqual(report['outcome'], 'review_without_status')
        self.assertIsNone(report['technical_status'])
        self.assertIn('never auto-replay', report['recovery'])

    def test_reconcile_status_without_review_is_unreviewed(self):
        fake = FakeGitHub(statuses=[self.our_status('success')])
        report, _ = self.reconcile(fake)
        self.assertEqual(report['outcome'], 'status_without_review')
        self.assertIn('maintainer retry', report['recovery'])

    def test_reconcile_no_evidence_and_forged_status(self):
        fake = FakeGitHub()
        report, _ = self.reconcile(fake)
        self.assertEqual(report['outcome'], 'no_evidence')
        # A status with our context but a foreign target proves nothing.
        forged = dict(self.our_status(), target_url='https://evil.example/actions/runs/9')
        report, _ = self.reconcile(FakeGitHub(statuses=[forged]))
        self.assertEqual(report['outcome'], 'no_evidence')
        # A review at another head is not evidence for this head either.
        report, _ = self.reconcile(FakeGitHub(reviews=[bot_review(sha='c' * 40)]))
        self.assertEqual(report['outcome'], 'no_evidence')

    def test_non_retryable_failure_reconciles_instead_of_failing_silently(self):
        self.env = patch.dict(os.environ, ENV)
        self.env.start()
        self.addCleanup(self.env.stop)
        done = {'id': 901, 'run_number': 1, 'status': 'completed', 'conclusion': 'failure',
                'updated_at': '2020-01-01T00:00:00Z', 'head_branch': 'main',
                'display_title': f'Review PR #1880 [{review.candidate_key(REVIEW_TASK)}] '
                                 f'issue #1900 retry=0'}
        jobs = self.jobs(validate='failure', publish='failure')  # ambiguous write
        fake = FakeGitHub(reviews=[bot_review()], statuses=[self.our_status()])
        with patch.object(review, 'worker_history', return_value=[done]), \
                patch.object(review, 'eligible_reviews', return_value=[REVIEW_TASK]), \
                patch.object(agent, 'worker_jobs', return_value=jobs), \
                patch.object(review, 'dispatch_one') as dispatch, \
                patch.object(review, 'api', fake.api), \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            review.dispatch_scan([], set(), set(), set())
        dispatch.assert_not_called()
        self.assertIn('MrMap-Review-Reconcile', out.getvalue())
        self.assertEqual(fake.posts, [])


if __name__ == '__main__':
    unittest.main()
