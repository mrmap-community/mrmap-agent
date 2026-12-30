"""Regression coverage for independent native workflow admission (no live API calls)."""
import io
import os
import unittest
from pathlib import Path
from unittest.mock import patch, call
from contextlib import redirect_stdout

import agent
from status import task_groups, phase_of
from dashboard import snapshot


TASK = {'issue': 670, 'kind': 'new', 'sha': 'a' * 40, 'issue_updated': 'b' * 64}
OTHER = {'issue': 742, 'kind': 'new', 'sha': 'a' * 40, 'issue_updated': 'c' * 64}
THIRD = {'issue': 1281, 'kind': 'new', 'sha': 'a' * 40, 'issue_updated': 'd' * 64}
ENV = {'CONTROLLER_REF': 'main', 'AGENT_ENABLED': 'true', 'AGENT_PARALLEL': '2',
       'AGENT_BATCH': '10', 'REQUESTED_ISSUE': '', 'ADMISSION_KEY': '',
       'ADMISSION_RETRY_OF': '0'}


def run(task=TASK, n=1, status='in_progress', retry_of=0):
    return {'id': 100 + n, 'run_number': n, 'status': status, 'head_branch': 'main',
            'name': 'MrMap Agent task', 'html_url': f'https://github.com/run/{100 + n}',
            'display_title': f"Process issue #{task['issue']} [{agent.candidate_key(task)}] retry={retry_of}"}


class DispatchTests(unittest.TestCase):
    def setUp(self):
        # Dispatcher fixtures print like production; the controller job
        # log must not read as a pause storm because of the self-test.
        redir = redirect_stdout(io.StringIO())
        redir.__enter__()
        self.addCleanup(redir.__exit__, None, None, None)
        # Build-dispatch tests keep the additive reviewer role out of the way;
        # the reviewer has its own suite in test_review. Real dispatcher runs
        # export REQUESTED_REVIEW, so it must be pinned here as well.
        env = patch.dict(os.environ, {**ENV, 'AGENT_REVIEW_ENABLED': 'false',
                                      'REQUESTED_ISSUE': '', 'REQUESTED_REVIEW': ''})
        env.start()
        self.addCleanup(env.stop)
        agent._REFETCH_CACHE.clear()
        self.addCleanup(agent._REFETCH_CACHE.clear)

    def test_storm_breaker_counts_only_failed_attempts_for_the_issue_in_window(self):
        from datetime import datetime, timedelta, timezone
        now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)

        def stamp(minutes_ago):
            return (now - timedelta(minutes=minutes_ago)).strftime('%Y-%m-%dT%H:%M:%SZ')

        def finished(task, n, conclusion, minutes_ago, status='completed', created=None):
            return {**run(task, n, status), 'conclusion': conclusion,
                    'created_at': created if created is not None else stamp(minutes_ago)}

        history = [
            finished(TASK, 1, 'failure', 10),
            finished(TASK, 2, 'failure', 30),
            finished(TASK, 3, 'success', 20),                    # success never counts
            finished(TASK, 4, 'failure', 600),                   # outside the window
            finished(OTHER, 5, 'failure', 5),                    # other issue
            finished(TASK, 6, None, 1, status='in_progress'),    # not completed
            finished(TASK, 7, 'cancelled', 8),                   # operator action
            finished(TASK, 8, 'timed_out', 40),                  # timeouts count
            finished(TASK, 9, 'failure', 2, created='garbage'),  # unparseable: ignored
        ]
        self.assertEqual(agent.storm_failures(history, 670, 360, now), 3)
        self.assertEqual(agent.storm_failures(history, 742, 360, now), 1)
        self.assertEqual(agent.storm_failures(history, 670, 15, now), 1)
        self.assertEqual(agent.storm_failures(history, 1281, 360, now), 0)

    def test_storm_breaker_ignores_prework_aborts(self):
        # A refresh-guard abort during a dependency merge burst is an
        # infrastructure failure of the attempt: it must not burn the storm
        # breaker. A model-stage death still counts against the limit.
        from datetime import datetime, timedelta, timezone
        agent._JOB_CACHE.clear()
        self.addCleanup(agent._JOB_CACHE.clear)
        now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
        stamp = (now - timedelta(minutes=10)).strftime('%Y-%m-%dT%H:%M:%SZ')
        aborted = [{**run(TASK, n, 'completed'), 'conclusion': 'failure', 'created_at': stamp}
                   for n in range(1, 5)]
        model = {**run(TASK, 9, 'completed'), 'conclusion': 'failure', 'created_at': stamp}
        jobs = {r['id']: [{'name': 'task / refresh', 'status': 'completed',
                           'conclusion': 'failure', 'steps': []}] for r in aborted}
        jobs[model['id']] = [{'name': 'task / work', 'status': 'completed',
                              'conclusion': 'failure', 'steps': []}]
        with patch.object(agent, 'worker_jobs', side_effect=lambda rid: jobs.get(rid)):
            self.assertEqual(agent.storm_failures(aborted + [model], 670, 360, now), 1)
            self.assertEqual(agent.recent_prework_aborts(aborted + [model], 670, now), 4)
            # Unavailable evidence never excuses a failure (fail closed).
            with patch.object(agent, 'worker_jobs', return_value=None):
                self.assertEqual(agent.storm_failures(aborted, 670, 360, now), 4)

    def test_conflict_task_falls_behind_ci_after_repeated_base_move_aborts(self):
        # A conflict task the refresh guard aborted CONFLICT_ABORT_LIMIT times
        # has proven only that develop keeps moving; it must not starve ci
        # repairs behind priority 0. Without abort evidence it keeps the lead.
        agent._JOB_CACHE.clear()
        self.addCleanup(agent._JOB_CACHE.clear)
        conflict = dict(TASK, kind='conflict')
        repair = dict(OTHER, kind='ci')
        from datetime import datetime, timedelta, timezone
        stamp = (datetime.now(timezone.utc) - timedelta(minutes=10)).strftime('%Y-%m-%dT%H:%M:%SZ')
        aborts = [{**run(conflict, n, 'completed'), 'conclusion': 'failure', 'created_at': stamp}
                  for n in range(1, agent.CONFLICT_ABORT_LIMIT + 1)]
        jobs = {r['id']: [{'name': 'task / refresh', 'status': 'completed',
                           'conclusion': 'failure', 'steps': []}] for r in aborts}
        with patch('agent.REVIEWERS', {'maintainer'}), \
                patch('agent.api', return_value=[{'number': 670}, {'number': 742}]), \
                patch('agent.candidate', side_effect=lambda n: {670: conflict, 742: repair}[n]), \
                patch.object(agent, 'worker_jobs', side_effect=lambda rid: jobs.get(rid)):
            self.assertEqual(agent.eligible_tasks('', history=aborts), [repair, conflict])
            self.assertEqual(agent.eligible_tasks('', history=[]), [conflict, repair])

    def test_exact_fingerprint_is_stable_and_changes_with_authorization(self):
        self.assertEqual(agent.candidate_key(TASK),
                         agent.candidate_key(dict(reversed(list(TASK.items())))))
        self.assertNotEqual(agent.candidate_key(TASK),
                            agent.candidate_key(dict(TASK, issue_updated='e' * 64)))
        self.assertNotEqual(agent.candidate_key(TASK),
                            agent.candidate_key(dict(TASK, sha='f' * 40)))

    def test_reserve_pending_runs_before_jobs_exist_and_dedupe_active_views(self):
        pending = run(status='pending')
        finished = run(OTHER, 2, 'completed')
        active, attempted, unknown = agent.reservations([pending, finished], [pending])
        self.assertEqual(active, {670})
        self.assertEqual(unknown, [])
        self.assertEqual(attempted, {(670, agent.candidate_key(TASK)),
                                     (742, agent.candidate_key(OTHER))})

    def test_active_recovery_counts_and_legacy_batch_fails_closed(self):
        recovery = {'status': 'queued', 'name': 'Process one issue',
                    'display_title': 'Process issue #742'}
        active, _, _ = agent.reservations([run()], [recovery])
        self.assertEqual(active, {670, 742})
        with self.assertRaisesRegex(RuntimeError, 'Legacy batch'):
            agent.reservations([], [{'status': 'in_progress', 'name': 'MrMap Agent',
                                     'display_title': 'mrmap-agent-wakeup'}])
        # New pending dispatcher wakeups are not worker reservations.
        self.assertEqual(agent.reservations([], [{'status': 'pending', 'name': 'MrMap Agent',
                                                 'display_title': agent.DISPATCH_TITLE}]),
                         (set(), set(), []))

    def test_rest_run_name_can_be_display_title_instead_of_workflow_name(self):
        record = run(status='pending')
        record.update(name=record['display_title'], path='.github/workflows/agent-work.yml')
        active, attempted, _ = agent.reservations([], [record])
        self.assertEqual(active, {670})
        self.assertEqual(attempted, {(670, agent.candidate_key(TASK))})
        recovery = {'status': 'queued', 'name': 'Process issue #742',
                    'display_title': 'Process issue #742', 'path': '.github/workflows/task.yml'}
        self.assertEqual(agent.reservations([], [recovery])[0], {742})
        with self.assertRaisesRegex(RuntimeError, 'Legacy batch'):
            agent.reservations([], [{'status': 'in_progress', 'name': 'old run name',
                                     'display_title': 'mrmap-agent-wakeup',
                                     'path': '.github/workflows/agent.yml'}])

    def test_unknown_active_identity_recovers_via_authoritative_refetch(self):
        # #86: an unrendered or transitional run-name is eventually consistent;
        # the authoritative single-run record resolves it within the same scan.
        stale = dict(run(), display_title='MrMap Agent task')
        with patch('agent.controller_api', return_value=run()) as fetch:
            active, attempted, unknown = agent.reservations([stale], [])
        self.assertEqual(active, {670})
        self.assertEqual(unknown, [])
        fetch.assert_called_once_with('actions/runs/101', missing=True)

    def test_persistent_ambiguity_reserves_capacity_instead_of_global_stop(self):
        # #86: a run that stays unknown never raises; it conservatively reserves
        # capacity and closes the scan it cannot be attributed to. The next
        # scan recovers once the record resolves, without duplicate scheduling.
        stale = dict(run(), display_title='garbage')
        with patch('agent.controller_api', return_value=stale):
            active, attempted, unknown = agent.reservations([stale], [])
        self.assertEqual((active, attempted), (set(), set()))
        self.assertEqual([record['run'] for record in unknown], [101])
        self.assertEqual(unknown[0]['reason'], 'unrecognized active worker identity')
        resolved = run()
        with patch('agent.worker_history', side_effect=[[stale], [resolved]]), \
                patch('agent.active_controller_runs', return_value=[]), \
                patch('agent.controller_api', side_effect=[stale, resolved]), \
                patch('agent.eligible_tasks', return_value=[OTHER]) as select, \
                patch('agent.dispatch_one') as dispatch:
            agent.dispatch()  # ambiguous: build admission closed, no exception
            select.assert_not_called()
            dispatch.assert_not_called()
            agent.dispatch()  # resolved: normal admission resumes, exactly once
            dispatch.assert_called_once_with(OTHER, 0)

    def test_deleted_active_record_is_dropped_not_reserved(self):
        # A list projection can outlive its run record. The authoritative 404
        # is definitive, unlike an unavailable record: no capacity is reserved
        # and admission stays open (27.12. ghost "garbage" run 401).
        ghost = dict(run(), display_title='garbage')
        with patch('agent.controller_api', return_value=None) as fetch:
            active, attempted, unknown = agent.reservations([], [ghost])
        self.assertEqual((active, attempted, unknown), (set(), set(), []))
        fetch.assert_called_once_with('actions/runs/101', missing=True)

    def test_blocked_reason_is_machine_readable(self):
        stale = dict(run(), display_title='garbage')
        with patch('agent.controller_api', return_value=stale), \
                patch('agent.worker_history', return_value=[stale]), \
                patch('agent.active_controller_runs', return_value=[]), \
                patch('agent.eligible_tasks') as select, \
                patch('agent.dispatch_one'), \
                patch('builtins.print') as out:
            agent.dispatch()
        select.assert_not_called()
        lines = [str(c) for c in out.call_args_list if 'MrMap-Dispatch-Blocked' in str(c)]
        self.assertTrue(lines)
        self.assertIn('unrecognized active worker identity', lines[0])

    def test_unrelated_run_is_isolated_by_authoritative_path(self):
        # Only proven-unrelated runs are ignored: the authoritative path
        # belongs to another workflow and the title carries no identity.
        impostor = {'id': 150, 'status': 'in_progress', 'name': 'MrMap Agent task',
                    'display_title': 'nightly maintenance'}
        authoritative = dict(impostor, path='.github/workflows/serena-eval.yml')
        with patch('agent.controller_api', return_value=authoritative):
            active, attempted, unknown = agent.reservations([], [impostor])
        self.assertEqual((active, attempted, unknown), (set(), set(), []))

    def test_transient_transport_error_retries_idempotent_reads(self):
        # #86: a short network blip must not fail the whole dispatch scan.
        import io as _io
        import json as _json
        from urllib.error import URLError

        calls = []

        class Resp(_io.StringIO):
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def urlopen(req, timeout=None):
            calls.append(1)
            if len(calls) == 1:
                raise URLError('connection reset by peer')
            return Resp(_json.dumps({'workflow_runs': []}))

        with patch('agent.urlopen', urlopen), patch.dict(os.environ, {'CONTROLLER_TOKEN': 't'}):
            self.assertEqual(agent.controller_api('actions/workflows/x/runs'), {'workflow_runs': []})
        self.assertEqual(len(calls), 2)
        # Mutations are never replayed on a transport error.
        calls.clear()

        def urlopen_write(req, timeout=None):
            calls.append(1)
            raise URLError('connection reset by peer')

        with patch('agent.urlopen', urlopen_write), patch.dict(os.environ, {'CONTROLLER_TOKEN': 't'}):
            with self.assertRaises(RuntimeError):
                agent.controller_api('actions/workflows/x/dispatches', {'a': 1})
        self.assertEqual(len(calls), 1)

    def test_unknown_review_identity_consumes_shared_capacity(self):
        # #86: an ambiguous review run may hold a fleet runner; it conservatively
        # consumes a shared admission slot and closes review admission only.
        review_run = {'id': 300, 'status': 'in_progress', 'name': 'MrMap Review task',
                      'path': '.github/workflows/review-work.yml',
                      'display_title': 'MrMap Review task'}
        with patch.dict(os.environ, {'AGENT_REVIEW_ENABLED': 'true',
                                     'AGENT_REVIEW_PARALLEL': '1'}), \
                patch('agent.controller_api', return_value=review_run), \
                patch('agent.worker_history', return_value=[]), \
                patch('agent.active_controller_runs', return_value=[review_run]), \
                patch('review.worker_history', return_value=[]), \
                patch('review.eligible_reviews') as rselect, \
                patch('review.dispatch_one') as rdispatch, \
                patch('agent.eligible_tasks', return_value=[TASK, OTHER, THIRD]), \
                patch('agent.dispatch_one') as bdispatch:
            agent.dispatch()
        # AGENT_PARALLEL=2 minus one conservative slot leaves exactly one build
        # dispatch; the review scan stays closed until the identity resolves.
        bdispatch.assert_called_once_with(TASK, 0)
        rselect.assert_not_called()
        rdispatch.assert_not_called()

    def test_full_cap_and_refill_while_other_worker_is_still_running(self):
        a, b = run(), run(OTHER, 2)
        with patch('agent.worker_history', side_effect=[[a, b], [a, dict(b, status='completed')]]), \
                patch('agent.active_controller_runs', return_value=[]), \
                patch('agent.eligible_tasks', return_value=[THIRD]) as select, \
                patch('agent.dispatch_one') as dispatch:
            agent.dispatch()
            select.assert_not_called()
            dispatch.assert_not_called()
            agent.dispatch()
            select.assert_called_once_with('', {670}, {
                (670, agent.candidate_key(TASK)), (742, agent.candidate_key(OTHER))},
                history=[a, dict(b, status='completed')])
            dispatch.assert_called_once_with(THIRD, 0)

    def test_scan_respects_batch_limit_and_manual_retry_generation(self):
        with patch.dict(os.environ, {'AGENT_PARALLEL': '8', 'AGENT_BATCH': '1'}), \
                patch('agent.worker_history', return_value=[]), \
                patch('agent.active_controller_runs', return_value=[]), \
                patch('agent.eligible_tasks', return_value=[TASK, OTHER]), \
                patch('agent.dispatch_one') as dispatch:
            agent.dispatch()
            dispatch.assert_called_once_with(TASK, 0)
        with patch.dict(os.environ, {'REQUESTED_ISSUE': '670', 'AGENT_ENABLED': 'false'}), \
                patch('agent.worker_history', return_value=[run(status='completed'),
                                                            run(n=2, status='completed', retry_of=1)]), \
                patch('agent.active_controller_runs', return_value=[]), \
                patch('agent.eligible_tasks', return_value=[TASK]), \
                patch('agent.dispatch_one') as dispatch:
            agent.dispatch()
            dispatch.assert_called_once_with(TASK, 2)

    def test_selection_reuses_candidate_gates_priority_and_attempt_history(self):
        repair = dict(OTHER, kind='review')
        with patch('agent.REVIEWERS', {'maintainer'}), \
                patch('agent.api', return_value=[{'number': 670}, {'number': 742}, {'number': 1281}]), \
                patch('agent.candidate', side_effect=lambda n: {670: TASK, 742: repair, 1281: None}[n]) as candidate:
            self.assertEqual(agent.eligible_tasks(''), [repair, TASK])
            self.assertEqual(agent.eligible_tasks('', attempted={(670, agent.candidate_key(TASK))}), [repair])
            candidate.reset_mock()
            self.assertEqual(agent.eligible_tasks('', excluded={670, 742}), [])
            candidate.assert_called_once_with(1281)
            self.assertEqual(agent.eligible_tasks('670', excluded={670}), [])
            self.assertEqual(agent.eligible_tasks('670', attempted={(670, agent.candidate_key(TASK))}), [TASK])
            self.assertEqual(agent.eligible_tasks('1281'), [])

    def test_reapproval_waits_for_capacity_and_retries_once(self):
        first = dict(run(status='completed'), created_at='2026-12-17T08:00:00Z')
        retry = dict(run(n=3, status='completed', retry_of=1), created_at='2026-12-17T09:00:00Z')
        history = [first, run(OTHER, 2)]
        approval = {'event': 'labeled', 'label': {'name': agent.APPROVED},
                    'actor': {'login': 'maintainer'}, 'created_at': '2026-12-17T07:59:00Z'}
        events = [approval]

        def api(path, **kwargs):
            if path.startswith('issues?'):
                return [{'number': 670}]
            if path.startswith('issues/670/events?'):
                self.assertTrue(kwargs['pages'])
                return events
            if path == 'collaborators/maintainer/permission':
                return {'permission': 'write'}
            self.fail(path)

        with patch('agent.REVIEWERS', {'maintainer'}), patch('agent.api', side_effect=api), \
                patch('agent.worker_history', return_value=history), \
                patch('agent.active_controller_runs', return_value=[]), \
                patch('agent.candidate', return_value=TASK), patch('agent.dispatch_one') as send:
            agent.dispatch()
            events.append(dict(approval, event='unlabeled'))
            events.append(dict(approval, created_at='2026-12-17T08:30:00Z'))
            with patch.dict(os.environ, {'AGENT_PARALLEL': '1'}):
                agent.dispatch()
            send.assert_not_called()
            agent.dispatch()
            send.assert_called_once_with(TASK, 1)
            history.insert(0, retry)
            events.append(dict(approval, label={'name': 'agent: paused'}, event='unlabeled',
                               created_at='2026-12-17T09:01:00Z'))
            agent.dispatch()
            send.assert_called_once_with(TASK, 1)
            events.append(dict(approval, created_at='2026-12-17T09:02:00Z'))
            agent.dispatch()
            self.assertEqual(send.call_args_list, [call(TASK, 1), call(TASK, 3)])

    def test_reapproval_rejects_ambiguous_time_revocation_and_read_only_actor(self):
        start = '2026-12-17T08:00:00Z'
        event = {'event': 'labeled', 'label': {'name': agent.APPROVED},
                 'actor': {'login': 'reader'}, 'created_at': '2026-12-17T08:01:00Z'}
        for change in ({'created_at': None}, {'created_at': 'invalid'}, {'created_at': start},
                       {'event': 'unlabeled'}, {'actor': None}, {}):
            with self.subTest(change=change), patch('agent.api', side_effect=[
                    [dict(event, **change)], {'permission': 'read' if not change else 'write'}]):
                self.assertFalse(agent.authorized_approval(670, after=start))

    def test_disabled_automatic_dispatch_does_not_read_or_write(self):
        with patch.dict(os.environ, {'AGENT_ENABLED': 'false'}), \
                patch('agent.worker_history') as history, patch('agent.dispatch_one') as dispatch:
            agent.dispatch()
            history.assert_not_called()
            dispatch.assert_not_called()

    def test_dispatch_confirms_run_id_and_does_not_replay_post(self):
        record = run()
        with patch('agent.controller_api', side_effect=[
                {'workflow_run_id': record['id']}, {'workflow_runs': []}, {'workflow_runs': [record]}]) as api, \
                patch('agent.time.sleep'):
            self.assertEqual(agent.dispatch_one(TASK, 0), record['id'])
            self.assertEqual(api.call_args_list[0], call('actions/workflows/agent-work.yml/dispatches', {
                'ref': 'main', 'inputs': {'issue': '670', 'candidate_key': agent.candidate_key(TASK),
                                          'retry_of': '0'}}))
            self.assertEqual(sum(len(c.args) == 2 for c in api.call_args_list), 1)
        with patch('agent.controller_api', side_effect=RuntimeError('ambiguous POST')) as api:
            with self.assertRaisesRegex(RuntimeError, 'ambiguous POST'):
                agent.dispatch_one(TASK, 0)
            api.assert_called_once()
        with patch('agent.controller_api', side_effect=[
                {'workflow_run_id': 101}, *[{'workflow_runs': []} for _ in range(6)]]) as api, \
                patch('agent.time.sleep'):
            with self.assertRaisesRegex(RuntimeError, 'not visible'):
                agent.dispatch_one(TASK, 0)
            self.assertEqual(sum(len(c.args) == 2 for c in api.call_args_list), 1)

    def test_api_read_failure_prevents_all_dispatch(self):
        with patch('agent.worker_history', side_effect=RuntimeError('API unavailable')), \
                patch('agent.dispatch_one') as dispatch:
            with self.assertRaises(RuntimeError):
                agent.dispatch()
            dispatch.assert_not_called()


class WorkerFenceTests(unittest.TestCase):
    def check(self, current, previous=(), task=TASK, key=None, retry_of=0):
        with patch.dict(os.environ, {**ENV, 'ADMISSION_KEY': key or agent.candidate_key(TASK),
                                     'ADMISSION_RETRY_OF': str(retry_of), 'GITHUB_RUN_ID': str(current['id'])}), \
                patch('agent.worker_history', return_value=[*previous, current]):
            return agent.admission_allowed(task)

    def test_first_attempt_allowed_but_duplicate_after_failure_is_not(self):
        first = run()
        duplicate = run(n=2)
        self.assertTrue(self.check(first))
        self.assertFalse(self.check(duplicate, [dict(first, status='completed', conclusion='failure')]))
        self.assertFalse(self.check(duplicate, [dict(first, status='completed', conclusion='cancelled')]))

    def test_retry_must_reference_latest_attempt_and_is_itself_deduplicated(self):
        first = run(status='completed')
        retry = run(n=2, retry_of=1)
        duplicate_retry = run(n=3, retry_of=1)
        self.assertTrue(self.check(retry, [first], retry_of=1))
        self.assertFalse(self.check(duplicate_retry, [first, retry], retry_of=1))
        self.assertTrue(self.check(run(n=4, retry_of=3), [first, retry, duplicate_retry], retry_of=3))
        self.assertFalse(self.check(run(n=4, retry_of=99), [first, retry], retry_of=99))

    def test_stale_candidate_or_invisible_record_never_admitted(self):
        self.assertFalse(self.check(run(), task=dict(TASK, sha='f' * 40)))
        with patch.dict(os.environ, {**ENV, 'ADMISSION_KEY': agent.candidate_key(TASK),
                                     'GITHUB_RUN_ID': '999'}), \
                patch('agent.worker_history', return_value=[run()]):
            with self.assertRaisesRegex(RuntimeError, 'Cannot verify'):
                agent.admission_allowed(TASK)

    def test_prepare_keeps_existing_policy_and_does_not_emit_prompt_for_duplicates(self):
        with patch('agent.candidate', return_value=None), patch('agent.admission_allowed') as fence, \
                patch('agent.output') as output:
            agent.prepare(670)
            fence.assert_not_called()
            output.assert_called_once_with('task', None)
        with patch('agent.candidate', return_value=(TASK, 'prompt')), \
                patch('agent.admission_allowed', return_value=False), patch('agent.output') as output:
            agent.prepare(670)
            output.assert_called_once_with('task', None)

    def test_legacy_recovery_still_passes_through_existing_policy(self):
        with patch.dict(os.environ, ENV), patch('agent.worker_history') as history:
            self.assertTrue(agent.admission_allowed(TASK))
            history.assert_not_called()


class WorkflowIntegrationTests(unittest.TestCase):
    def test_queued_worker_and_nested_jobs_visible_in_dashboard(self):
        record = run(status='pending')
        self.assertEqual(task_groups(record, []), {670: {}})
        self.assertEqual(phase_of({}), ('queued', ''))
        self.assertEqual(snapshot([(record, [])])[1][670], [('queued', record)])
        job = {'id': 42, 'name': 'task / work', 'status': 'in_progress',
               'runner_name': 'mrmap-runner-docker-0123456789ab'}
        groups = task_groups(record, [job])
        self.assertEqual(groups, {670: {'work': job}})
        self.assertEqual(snapshot([(record, [job])])[0][job['runner_name']][0][2], 670)

    def test_native_dispatch_and_existing_issue_lock_are_wired(self):
        workflows = Path(__file__).resolve().parents[1] / '.github/workflows'
        dispatcher = (workflows / 'agent.yml').read_text()
        worker = (workflows / 'agent-work.yml').read_text()
        task = (workflows / 'task.yml').read_text()
        self.assertIn('group: mrmap-dispatch', dispatcher)
        self.assertIn('python3 automation/agent.py dispatch', dispatcher)
        self.assertNotIn('matrix:', dispatcher)
        self.assertIn('workflows: [MrMap Agent task, Process one issue, MrMap Review task]', dispatcher)
        self.assertIn('types: [completed]', dispatcher)
        self.assertIn('actions: write', dispatcher)
        self.assertIn("run-name: 'Process issue #", worker)
        self.assertIn('uses: ./.github/workflows/task.yml', worker)
        self.assertIn('issue: ${{ fromJSON(inputs.issue) }}', worker)
        self.assertIn('admission_retry_of: ${{ fromJSON(inputs.retry_of) }}', worker)
        self.assertIn("github.event_name != 'pull_request'", task)
        self.assertIn('uses: ./.github/workflows/agent-work.yml', (workflows / 'controller-tests.yml').read_text())
        self.assertNotIn('actions: write', worker)
        self.assertIn('group: mrmap-issue-', task)
        self.assertIn('cancel-in-progress: false', task)
        self.assertIn('ADMISSION_KEY:', task)
        self.assertIn('ADMISSION_RETRY_OF:', task)
        self.assertIn('python3 automation/agent.py prepare', task)
        # Observers must not be re-triggered by every worker or relay event.
        self.assertIn("github.event.workflow_run.conclusion == 'success'", dispatcher)
        self.assertNotIn('repository_dispatch:', dispatcher)
        for name in ('status.yml', 'dashboard.yml'):
            observer = (workflows / name).read_text()
            self.assertNotIn('workflow_run:', observer)
            self.assertNotIn('repository_dispatch:', observer)
            self.assertIn('schedule:', observer)
            self.assertIn('workflow_dispatch:', observer)


if __name__ == '__main__':
    unittest.main()
