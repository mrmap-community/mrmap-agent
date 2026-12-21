"""End-to-end lifecycle integration for the self-healing agent (#72, parent #68).

Combines the merged work packages — status reconciliation (#69), transient
failure recovery (#70) and independent diagnosis (#71) — against in-memory
GitHub fakes to verify the whole approved-issue-to-human-review loop:
automatic recovery, the shared recovery contract between the build and the
review plane, concurrent dispatch exclusion, external blockers, explicit
human pauses and the untouched human merge gate. Staged rollout and
rollback are documented in agent-lifecycle-rollout.md.
"""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import agent
import review
import status as status_module
# Import the sibling test modules, not their classes: importing TestCase
# classes into this module's namespace would make the loader run them twice.
import test_agent as _agent_tests
import test_review as _review_tests


def write_json(data):
    handle = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
    json.dump(data, handle)
    handle.close()
    return handle.name


def agent_escalation_request(sel):
    """Run the build plane to CI-budget exhaustion; return its escalation comment body."""
    sel.ci_failure()
    sel.repair_commits(3)
    with patch.object(agent, 'CI_BUDGET', 3), patch.object(agent, 'api', side_effect=sel.api):
        assert sel.candidate(ci=True) is None
    assert len(sel.comments) == 1
    return sel.comments[0]['body']


class RecoveryContract(unittest.TestCase):
    """The two planes only talk through GitHub-native marker comments."""

    def test_agent_escalation_feeds_diagnosis_feeds_one_bounded_repair(self):
        # 1. Build plane: exhausted CI repair budget escalates AND requests a diagnosis.
        sel = _agent_tests.TaskSelection()
        sel.setUp()
        body = agent_escalation_request(sel)
        self.assertIn(f'<!-- mrmap-diagnosis-request 8 {sel.sha} -->', body)
        self.assertIn('<!-- mrmap-ci-escalation', body)

        # 2. Review plane: that very escalation comment is the only input that
        #    turns the PR into a diagnosis candidate — even while CI is red.
        #    (The two fakes use different issue numbers; the marker *format*
        #    below is copied verbatim — that format is the shared contract.)
        body = body.replace('diagnosis-request 8 ', 'diagnosis-request 1880 ')
        gh = _review_tests.FakeGitHub(runs=[_review_tests.ci_run('failure')], issue_comments=[{'body': body, 'user': {'login': agent.BOT}}])
        with patch.dict(os.environ, _review_tests.ENV), patch.object(review, 'api', gh.api):
            task = review.candidate(1880)
        self.assertEqual(task['kind'], 'diagnosis')

        # 3. The published plan unblocks exactly one further repair on the same head.
        plan = ('<!-- mrmap-diagnosis 8 ' + sel.sha + ' ' + 'e' * 64 + ' -->\n'
                'Root cause: runner network flake; rerun the prepare step.')
        sel.comments.append({'body': plan, 'user': {'login': review.review_bot()}})
        with patch.object(agent, 'CI_BUDGET', 3), patch.object(agent, 'api', side_effect=sel.api):
            task = sel.candidate(ci=True)
        self.assertIsNotNone(task)
        self.assertEqual(task['kind'], 'ci')
        self.assertEqual(len([c for c in sel.comments if 'mrmap-ci-escalation' in c['body']]), 1)

        # 4. After that repair the head moves; the old plan grants nothing and
        #    the human gate closes again with a fresh escalation (new sha).
        sel.own_pr()
        sel.prs[0]['head']['sha'] = '9' * 40
        sel.commits = ([{'commit': {'message': 'fix: repair\n\nMrMap-CI: ' + sel.sha}}]
                       + [{'commit': {'message': 'fix: repair\n\nMrMap-CI: ' + x * 40}} for x in 'bcdef'])
        with patch.object(agent, 'CI_BUDGET', 3), patch.object(agent, 'api', side_effect=sel.api):
            self.assertIsNone(sel.candidate(ci=True))
        self.assertEqual(len([c for c in sel.comments if 'mrmap-ci-escalation' in c['body']]), 2)

    def test_diagnosis_plan_for_a_different_head_grants_nothing(self):
        sel = _agent_tests.TaskSelection()
        sel.setUp()
        agent_escalation_request(sel)
        sel.comments.append({'body': '<!-- mrmap-diagnosis 8 ' + 'c' * 40 + ' ' + 'e' * 64 + ' -->'})
        with patch.object(agent, 'CI_BUDGET', 3), patch.object(agent, 'api', side_effect=sel.api):
            self.assertIsNone(sel.candidate(ci=True))


class StalledReviewSelfHeals(unittest.TestCase):
    """Repeated findings pause the reviewer and immediately ask for a diagnosis."""

    def publish(self, gh, data, task):
        before = len(gh.posts)
        with patch.dict(os.environ, {**_review_tests.ENV, 'TASK': json.dumps(task), 'WORK_RESULT': 'success',
                                     'REVIEW_JSON': write_json(data)}), \
                patch.object(review, 'api', gh.api), patch.object(agent, 'api', gh.api):
            review.publish(1880)
        # Mirror published issue comments into the fake's readable state,
        # exactly as GitHub would for the next scan.
        for path, posted in gh.posts[before:]:
            if path == 'issues/1900/comments':
                gh.issue_comments.append({'body': posted['body'], 'user': {'login': review.review_bot()},
                                          'created_at': '2026-12-20T10:00:01Z'})
            elif path == 'issues/1900/labels':
                gh.issue['labels'] += [{'name': name} for name in posted['labels']]

    def test_repeated_findings_hold_request_diagnose_and_answer(self):
        fp = review.fingerprint({**_review_tests.finding(), 'fingerprint': None})
        gh = _review_tests.FakeGitHub(reviews=[{'id': 501, 'state': 'CHANGES_REQUESTED', 'commit_id': 'c' * 40,
                                  'user': {'login': 'mrmap-review-bot[bot]'},
                                  'submitted_at': '2026-12-18T10:00:00Z',
                                  'body': ('**review**\nMrMap-Review-Commit: ' + 'c' * 40 +
                                           '\n<!-- MrMap-Review-Meta: ' + json.dumps(
                                          {'v': 1, 'verdict': 'changes', 'fingerprints': [fp]}) +
                                           ' -->')}])
        task = {'pr': 1880, 'issue': 1900, 'kind': 'review', 'branch': 'agent/issue-1900',
                'base': 'develop', 'sha': _review_tests.SHA, 'cycles': 1, 'issue_updated': 'c' * 64}
        self.publish(gh, _review_tests.review_json(), task)
        # Machine hold is visible but never creates a human pause label.
        bodies = '\n'.join(comment['body'] for comment in gh.issue_comments)
        self.assertIn(f'<!-- mrmap-diagnosis-request 1880 {_review_tests.SHA} -->', bodies)
        self.assertNotIn('agent: paused', [label['name'] for label in gh.issue['labels']])
        # The review plane may still diagnose the exact head it stalled on.
        with patch.dict(os.environ, _review_tests.ENV), patch.object(review, 'api', gh.api):
            diagnose = review.candidate(1880)
        self.assertEqual(diagnose['kind'], 'diagnosis')
        # The plan answers the request; no further diagnosis is dispatched.
        self.publish(gh, {
            'root_cause': 'Repairs never touched the failing permission path.',
            'plan': [{'action': 'Fix the permission class', 'evidence': 'Review 501 P1 finding'}],
            'confidence': 'medium'}, diagnose)
        published = [comment['body'] for comment in gh.issue_comments
                     if 'mrmap-diagnosis 1880' in comment['body']]
        self.assertEqual(len(published), 1)
        # The stalled head now carries the published formal review; like GitHub,
        # the fake shows it as reviewed and the loop stops without a human.
        gh.reviews.append({'id': 502, 'state': 'CHANGES_REQUESTED',
                           'commit_id': gh.posts_to('pulls/1880/reviews')[-1]['commit_id'],
                           'user': {'login': 'mrmap-review-bot[bot]'},
                           'body': gh.posts_to('pulls/1880/reviews')[-1]['body'],
                           'submitted_at': '2026-12-18T12:00:00Z'})
        with patch.dict(os.environ, _review_tests.ENV), patch.object(review, 'api', gh.api):
            self.assertIsNone(review.candidate(1880))
        # No automated merge approvals were ever posted.
        self.assertTrue(all(p['event'] != 'APPROVE' for p in gh.posts_to('pulls/1880/reviews')))


    def test_stalled_native_review_waits_then_consumes_independent_plan(self):
        sel = _agent_tests.TaskSelection()
        sel.setUp()
        sel.own_pr()
        sel.reviews = [_review_tests.bot_review(sha=sel.sha[:39] + c, review_id=500+i)
                       for i, c in enumerate('bc')]
        sel.reviews.append(_review_tests.bot_review(sha=sel.sha, review_id=502))
        sel.commits = [{'commit': {'message': 'initial commit'}}]
        with patch.object(agent, 'api', sel.api), patch.object(agent, 'BASE', 'develop'), \
                patch.object(agent, 'REVIEWERS', {review.review_bot()}), \
                patch.dict(os.environ, {'AGENT_REVIEW_MAX_CYCLES': '3'}):
            self.assertIsNone(agent.candidate(7))
            sel.comments.append(_review_tests.diagnosis_request_comment(pn=8, sha=sel.sha))
            self.assertIsNone(agent.candidate(7))
            sel.comments.append(_review_tests.diagnosis_plan_comment(pn=8, sha=sel.sha))
            task = agent.candidate(7)
            self.assertEqual(task['kind'], 'review')
            self.assertEqual(task['reviews'], [502])
            self.assertEqual(task['diagnosis'], 'e' * 64)
            # Native review handling and human pauses remain authoritative.
            sel.issue['labels'].append({'name': agent.PAUSED})
            self.assertIsNone(agent.candidate(7))


class HardStops(unittest.TestCase):
    def eligible(self, sel):
        with patch.dict(os.environ, {'AGENT_ENABLED': 'true'}), \
                patch.object(agent, 'api', side_effect=sel.api), \
                patch.object(agent, 'REVIEWERS', {'maintainer'}), \
                patch.object(agent, 'BASE', 'develop'):
            return agent.eligible_tasks('', history=[])

    def test_human_pause_blocks_both_planes(self):
        sel = _agent_tests.TransientRecovery()
        sel.setUp()
        sel.issue['labels'].append({'name': agent.PAUSED})
        self.assertEqual(self.eligible(sel), [])
        gh = _review_tests.FakeGitHub(issue=_review_tests.issue_fixture(labels=('agent: approved', 'agent: paused')),
                        issue_comments=[{'body': f'<!-- mrmap-diagnosis-request 1880 {_review_tests.SHA} -->'}])
        with patch.dict(os.environ, _review_tests.ENV), patch.object(review, 'api', gh.api):
            self.assertIsNone(review.candidate(1880))
        self.assertEqual(gh.posts, [])

    def test_external_blocker_waits_without_pausing(self):
        sel = _agent_tests.TransientRecovery()
        sel.setUp()
        sel.blockers = [{'state': 'open'}]
        self.assertEqual(self.eligible(sel), [])
        self.assertNotIn(agent.PAUSED, [label['name'] for label in sel.issue['labels']])
        self.assertEqual(sel.comments, [])

    def test_transient_outage_never_pauses_or_escalates_within_bounds(self):
        tr = _agent_tests.TransientRecovery()
        tr.setUp()
        tr.own_pr()
        tasks = tr.select([tr.worker_run(1, at='2999-01-01T00:00:00Z')], failed_stage='prepare')
        # Backoff window: nothing dispatched early, nothing paused, nothing escalated.
        self.assertEqual(tasks, [])
        self.assertEqual(tr.comments, [])
        self.assertNotIn(agent.PAUSED, [label['name'] for label in tr.issue['labels']])


class DispatchExclusion(unittest.TestCase):
    def test_issue_under_diagnosis_is_not_admitted_for_build_work(self):
        task = {'pr': 1880, 'issue': 1900, 'kind': 'diagnosis', 'branch': 'agent/issue-1900',
                'base': 'develop', 'sha': 'e' * 40, 'cycles': 0, 'issue_updated': 'c' * 64}
        diagnose_run = {'id': 401, 'run_number': 5, 'status': 'in_progress', 'head_branch': 'main',
                        'name': 'MrMap Review task', 'path': '.github/workflows/review-work.yml',
                        'display_title': f'Diagnose PR #1880 [{review.candidate_key(task)}] '
                                         'issue #1900 retry=0'}
        build_task = {'issue': 1900, 'kind': 'new', 'sha': _review_tests.SHA, 'issue_updated': 'c' * 64}
        with patch.dict(os.environ, {**_review_tests.ENV}), \
                patch.object(agent, 'worker_history', return_value=[]), \
                patch.object(agent, 'active_controller_runs', return_value=[diagnose_run]), \
                patch.object(agent, 'reservations', return_value=(set(), set(), [])), \
                patch.object(agent, 'eligible_tasks', return_value=[build_task]) as select, \
                patch.object(agent, 'dispatch_one'), \
                patch.object(review, 'dispatch_scan'):
            agent.dispatch()
        # The issue under active diagnosis stays excluded from build admission,
        # and the diagnosis run reserves its PR through the shared identity parser.
        self.assertEqual(select.call_args[0][1], {1900})
        prs, issues, attempted, unknown = review.reservations([diagnose_run])
        self.assertEqual((prs, issues), ({1880}, {1900}))
        self.assertEqual(attempted, {(1880, review.candidate_key(task))})
        self.assertEqual(unknown, [])


class StatusReconciliation(unittest.TestCase):
    def test_stale_failure_gives_way_to_head_evidence_human_pause_wins(self):
        pr = {'number': 8, 'draft': False, 'head': {'sha': _review_tests.SHA, 'ref': 'agent/issue-7'}}
        old_run = {'id': 1, 'workflow_id': 3, 'event': 'pull_request', 'status': 'completed',
                   'conclusion': 'failure', 'created_at': '2026-12-18T00:00:00Z'}
        new_run = dict(old_run, id=2, conclusion='success', created_at='2026-12-19T00:00:00Z')
        with patch.object(status_module, 'open_pr', return_value=pr), \
                patch.object(status_module, 'head_ci_runs', return_value=[new_run]):
            # A recorded failure is stale once newer CI evidence exists for the exact head.
            self.assertEqual(status_module.reconcile_failure(7, '2026-12-18T12:00:00Z'), 'review')
        with patch.object(status_module, 'open_pr', return_value=pr), \
                patch.object(status_module, 'head_ci_runs', return_value=[old_run]):
            self.assertIsNone(status_module.reconcile_failure(7, '2026-12-18T12:00:00Z'))

        approved = [agent.APPROVED]
        task = ('failed', '', None, False, '2026-12-18T12:00:00Z')
        with patch.object(status_module, 'reconcile_failure', return_value='review'), \
                patch.object(status_module, 'evidence_phase', return_value=('review', None)):
            phase, review_phase = status_module.resolve_phase(7, task, 'failed', approved)
            self.assertEqual((phase, review_phase), ('review', None))
        # An explicit human pause outranks every reconciliation result.
        phase, review_phase = status_module.resolve_phase(
            7, task, 'failed', [agent.APPROVED, 'agent: paused'])
        self.assertEqual((phase, review_phase), ('paused', None))


if __name__ == '__main__':
    unittest.main()
