"""Tests for the babysit-pr watcher. No network: the CLI calls are replaced."""

import contextlib
import importlib.util
import io
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
SCRIPT = Path(__file__).parents[1] / 'plugins/scrm-babysit-pr/skills/scrm-babysit-pr/scripts/pr_watch.py'
spec = importlib.util.spec_from_file_location('pr_watch', SCRIPT)
pr_watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pr_watch)

PR = {'platform': 'github', 'owner': 'o', 'repo': 'r', 'number': 1}


def run(name, conclusion, started, workflow='CI', event='push'):
    return {
        '__typename': 'CheckRun', 'id': f'{name}-{started}', 'name': name, 'startedAt': started,
        'status': 'COMPLETED' if conclusion else 'QUEUED', 'conclusion': conclusion,
        'checkSuite': {'workflowRun': {'event': event, 'workflow': {'name': workflow}} if workflow else None},
    }


def page(checks, next_cursor=None, head='a' * 40):
    contexts = {'nodes': checks, 'pageInfo': {'hasNextPage': bool(next_cursor), 'endCursor': next_cursor}}
    return {'data': {'repository': {'pullRequest': {
        'state': 'OPEN', 'isDraft': False, 'headRefOid': head, 'mergeable': 'MERGEABLE',
        'comments': {'nodes': []}, 'reviews': {'nodes': []}, 'reviewThreads': {'nodes': []},
        'commits': {'nodes': [{'commit': {'statusCheckRollup': {'contexts': contexts}}}]},
    }}}}


def checks_of(*pages):
    with mock.patch.object(pr_watch, 'run_json', side_effect=list(pages)):
        return pr_watch.github_snapshot(PR)['checks']


def snapshot(**changes):
    return {'state': 'open', 'draft': False, 'head': 'a' * 40, 'merge': 'mergeable',
            'checks': {}, 'runs': {}, 'threads': {}, 'comments': {}, 'votes': {}, **changes}


class GithubChecks(unittest.TestCase):
    def test_same_job_name_in_two_workflows_keeps_the_failure(self):
        checks = checks_of(page([run('build', 'FAILURE', '1', 'CI'), run('build', 'SUCCESS', '2', 'Docs')]))
        self.assertEqual(checks, {'CI / build (push)': 'failure', 'Docs / build (push)': 'success'})

    def test_newest_run_wins_in_any_order(self):
        checks = checks_of(page([run('build', 'SUCCESS', '2'), run('build', 'FAILURE', '1')]))
        self.assertEqual(list(checks.values()), ['success'])

    def test_queued_run_without_start_time_is_the_newest(self):
        checks = checks_of(page([run('build', None, None), run('build', 'FAILURE', '1')]))
        self.assertEqual(list(checks.values()), ['queued'])

    def test_run_cancelled_before_its_start_does_not_hide_the_newer_run(self):
        checks = checks_of(page([run('build', 'CANCELLED', None), run('build', 'SUCCESS', '2')]))
        self.assertEqual(list(checks.values()), ['success'])

    def test_new_commit_between_two_pages_is_an_error(self):
        with self.assertRaises(RuntimeError):
            checks_of(page([run('a', 'SUCCESS', '1')], 'next'), page([run('b', 'FAILURE', '1')], head='b' * 40))

    def test_reads_all_pages(self):
        checks = checks_of(page([run('a', 'SUCCESS', '1')], 'next'), page([run('b', 'FAILURE', '1')]))
        self.assertEqual(len(checks), 2)

    def test_check_from_an_external_app_keeps_its_name(self):
        self.assertEqual(checks_of(page([run('Sonar', 'SUCCESS', '1', None)])), {'Sonar': 'success'})

    def test_status_context_and_no_checks(self):
        status = {'__typename': 'StatusContext', 'id': 's1', 'context': 'CodeRabbit', 'state': 'PENDING'}
        self.assertEqual(checks_of(page([status])), {'CodeRabbit': 'pending'})
        empty = page([])
        empty['data']['repository']['pullRequest']['commits']['nodes'][0]['commit']['statusCheckRollup'] = None
        self.assertEqual(checks_of(empty), {})


class AzureChecks(unittest.TestCase):
    def test_build_id_is_the_run(self):
        info = {'repository': {'id': 'r', 'project': {'name': 'p'}}, 'status': 'active',
                'lastMergeSourceCommit': {'commitId': 'a' * 40}}
        policies = [
            {'configuration': {'settings': {'displayName': 'Build'}}, 'status': 'rejected', 'context': {'buildId': 7}},
            {'configuration': {'type': {'displayName': 'Reviewers'}}, 'status': 'approved', 'context': None},
        ]
        pr = {'platform': 'azure', 'org': 'o', 'number': 1}
        with mock.patch.object(pr_watch, 'run_json', side_effect=[info, policies, {'value': []}]):
            snap = pr_watch.azure_snapshot(pr)
        self.assertEqual(snap['checks'], {'Build': 'rejected', 'Reviewers': 'approved'})
        self.assertEqual(snap['runs'], {'Build': 7, 'Reviewers': None})


class Diff(unittest.TestCase):
    def test_failure_of_a_new_run_is_reported(self):
        old = snapshot(checks={'lint': 'failure', 'test': 'success'}, runs={'lint': 1, 'test': 1})
        new = snapshot(checks={'lint': 'failure', 'test': 'success'}, runs={'lint': 2, 'test': 2})
        self.assertEqual(pr_watch.diff(old, new), ["CHECK 'lint' failure -> failure"])

    def test_old_result_after_a_new_commit_is_not_a_new_failure(self):
        old = snapshot(checks={'Build': 'rejected'}, runs={'Build': 7})
        self.assertEqual(pr_watch.diff(old, {**old, 'head': 'b' * 40}), ['NEW COMMIT bbbbbbbb'])

    def test_no_events_without_changes(self):
        same = snapshot(checks={'lint': 'failure'}, runs={'lint': 1})
        self.assertEqual(pr_watch.diff(same, same), [])


class Baseline(unittest.TestCase):
    def test_lists_comments_without_a_thread_but_not_our_own(self):
        comments = {
            'c1': pr_watch.comment('ann', 'conversation', 'Please rename this'),
            'c2': pr_watch.comment('me', 'conversation', 'Done\n_AI-generated reply (scrm-babysit-pr)_'),
            't3': pr_watch.comment('bob', 'a.py (thread T1)', 'Resolved long ago'),
        }
        with contextlib.redirect_stdout(io.StringIO()) as out:
            pr_watch.print_baseline('url', snapshot(comments=comments, threads={'T1': 'resolved'}), 0)
        self.assertIn('COMMENT c1 by ann on conversation: Please rename this', out.getvalue())
        self.assertEqual(out.getvalue().count('COMMENT '), 1)


class Merge(unittest.TestCase):
    def test_conflict_survives_while_the_platform_recalculates(self):
        conflict = snapshot(merge='conflicting')
        for waiting in ('unknown', 'queued', 'notset'):
            current = pr_watch.keep_known_merge(conflict, snapshot(merge=waiting))
            self.assertEqual(pr_watch.diff(conflict, current), [])
            self.assertEqual(pr_watch.diff(current, snapshot()), ['MERGE conflicting -> mergeable'])


if __name__ == '__main__':
    unittest.main()
