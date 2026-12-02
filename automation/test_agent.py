import unittest
from unittest.mock import patch
import agent


class TaskSelection(unittest.TestCase):
    def setUp(self):
        self.issue = {'state': 'open', 'labels': [{'name': agent.APPROVED}], 'updated_at': 'time', 'title': 'Example', 'body': 'Test'}
        self.blockers, self.children, self.prs, self.commits, self.reviews, self.runs = [], [], [], [], [], []
        self.linked, self.orphan = 0, None
        self.sha = 'a' * 40
        self.base_sha = 'b' * 40

    def api(self, path, *args, **kwargs):
        path = path.split('?')[0]
        if path == 'issues/7': return self.issue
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
        self.assertIsNone(self.candidate())

    def test_ci(self):
        self.own_pr()
        self.runs = [{'id': 42, 'workflow_id': 3, 'event': 'pull_request', 'head_branch': 'agent/issue-7', 'status': 'completed', 'conclusion': 'failure'}]
        self.assertIsNone(self.candidate())
        self.assertEqual(self.candidate(ci=True)['kind'], 'ci')
        self.runs[0]['status'] = 'in_progress'
        self.assertIsNone(self.candidate(ci=True))

    def test_ci_cap(self):
        self.own_pr()
        self.commits = [{'commit': {'message': 'MrMap-CI: ' + x * 40}} for x in 'bcd']
        self.assertIsNone(self.candidate(ci=True))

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
        for path in ['.github/workflows/test.yml', '.opencode/config.json', 'x/opencode.json', '.gitmodules']:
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


if __name__ == '__main__':
    unittest.main()
