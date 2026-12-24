#!/usr/bin/env python3
"""Wait until a pull request changes, print what changed, then exit.

Works with GitHub (gh CLI) and Azure DevOps (az CLI with the azure-devops extension).

First run (no state file yet): save a baseline, print a summary, exit.
Later runs: check right away, then every --interval seconds. Exit as soon as
something changes, the PR is closed, the deadline passes, or --max-wait minutes pass.
The state file lives in the OS temp directory and is updated on every poll.
"""

from __future__ import annotations  # keeps Python 3.9 working (python3 of macOS)

import argparse
import json
import subprocess
import sys
import tempfile
import time
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Any

AI_MARKER = 'scrm-babysit-pr'
PENDING = {'queued', 'in_progress', 'waiting', 'pending', 'requested', 'expected', 'running'}
PASSED = {'success', 'approved', 'skipped', 'neutral', 'notapplicable'}
MERGE_UNSETTLED = {'unknown', 'queued', 'notset'}
# GitHub only: comments from anyone else are marked [outside].
TRUSTED_ROLES = {'OWNER', 'MEMBER', 'COLLABORATOR'}
TRUSTED_BOTS = {
    'chatgpt-codex-connector', 'claude', 'coderabbitai', 'copilot-pull-request-reviewer',
    'github-advanced-security', 'sonarqubecloud',
}
AZURE_VOTES = {10: 'approved', 5: 'approved with suggestions', 0: 'no vote', -5: 'waiting for author', -10: 'rejected'}
AZURE_STATES = {'active': 'open', 'completed': 'merged', 'abandoned': 'closed'}
MAX_FAILURES = 3

PR = dict[str, Any]
Snapshot = dict[str, Any]

GITHUB_QUERY = """
query($owner: String!, $repo: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      state isDraft headRefOid mergeable ...who
      comments(last: 100) { pageInfo { hasPreviousPage } nodes { databaseId ...who body } }
      reviews(last: 100) { pageInfo { hasPreviousPage } nodes { databaseId ...who state body } }
      reviewThreads(last: 100) {
        pageInfo { hasPreviousPage }
        nodes {
          id isResolved path
          comments(first: 100) { pageInfo { hasNextPage } nodes { databaseId ...who body } }
        }
      }
      commits(last: 1) {
        nodes { commit { statusCheckRollup { contexts(first: 100, after: $cursor) {
          pageInfo { hasNextPage endCursor }
          nodes {
            __typename
            ... on CheckRun {
              id name status conclusion startedAt
              checkSuite { workflowRun { event workflow { name } } }
            }
            ... on StatusContext { id context state }
          }
        } } } }
      }
    }
  }
}
fragment who on Comment { author { __typename login } authorAssociation viewerDidAuthor }
"""


def run_json(cmd: list[str]) -> Any:
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd[:4])} failed: {result.stderr.strip()[:300]}")
    return json.loads(result.stdout)


def parse_url(url: str) -> PR:
    parts = urllib.parse.urlparse(url)
    path = [urllib.parse.unquote(p) for p in parts.path.split('/') if p]
    if parts.netloc == 'github.com' and len(path) >= 4 and path[2] == 'pull':
        return {'platform': 'github', 'owner': path[0], 'repo': path[1], 'number': int(path[3])}
    if parts.netloc == 'dev.azure.com' and len(path) >= 6 and path[2] == '_git' and path[4] == 'pullrequest':
        org = f'https://dev.azure.com/{path[0]}'
        return {'platform': 'azure', 'org': org, 'project': path[1], 'repo': path[3], 'number': int(path[5])}
    if parts.netloc.endswith('.visualstudio.com') and len(path) >= 5 and path[1] == '_git' and path[3] == 'pullrequest':
        org = f'https://{parts.netloc}'
        return {'platform': 'azure', 'org': org, 'project': path[0], 'repo': path[2], 'number': int(path[4])}
    sys.exit(f'Unsupported PR URL: {url}')


def one_line(text: str) -> str:
    """File, check and user names come from outside. A line break in them must not look like a new event."""
    return ' '.join(''.join(ch if ch.isprintable() else ' ' for ch in text).split())


def comment(author: str, where: str, body: str | None, *, outside: bool, bot: bool = False,
            thread: str | None = None) -> dict[str, Any]:
    lines = (body or '').strip().splitlines()
    text = ' '.join((body or '').split())
    return {
        'author': author,
        'where': where,
        'thread': thread,
        'text': text[:160] + ('...' if len(text) > 160 else ''),
        # Only the last line counts, so a human quote-reply of our comment is not tagged.
        # Anyone can copy the marker, so it does not count in a comment from outside.
        'ai': not outside and bool(lines) and AI_MARKER in lines[-1],
        'outside': outside,
        'bot': bot,
    }


def login(node: dict[str, Any]) -> str:
    return (node.get('author') or {}).get('login', 'ghost')


def is_bot(node: dict[str, Any]) -> bool:
    return (node.get('author') or {}).get('__typename') == 'Bot'


def is_outside(node: dict[str, Any]) -> bool:
    """True if the author has no known access to the repo and is not a review bot we know."""
    if is_bot(node):
        trusted = login(node) in TRUSTED_BOTS
    else:
        trusted = node['authorAssociation'] in TRUSTED_ROLES
    return not (trusted or node['viewerDidAuthor'])


def github_comment(node: dict[str, Any], where: str, thread: str | None = None) -> dict[str, Any]:
    return comment(login(node), where, node['body'], outside=is_outside(node), bot=is_bot(node), thread=thread)


def strangers_wrote(p: dict[str, Any]) -> bool:
    """True if a person from outside opened the PR or wrote on it, or if we cannot see all comments."""
    lists = [p['comments'], p['reviews'], *(t['comments'] for t in p['reviewThreads']['nodes'])]
    cut_off = any(any(part['pageInfo'].values()) for part in (*lists, p['reviewThreads']))
    nodes = [p, *(node for part in lists for node in part['nodes'])]
    return cut_off or any(is_outside(node) and not is_bot(node) for node in nodes)


def github_page(pr: PR, cursor: str | None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the pull request and one page of its checks."""
    data = run_json([
        'gh', 'api', 'graphql', '-f', f'query={GITHUB_QUERY}',
        '-f', f"owner={pr['owner']}", '-f', f"repo={pr['repo']}", '-F', f"number={pr['number']}",
    ] + (['-f', f'cursor={cursor}'] if cursor else []))
    p = data['data']['repository']['pullRequest']
    commits = p['commits']['nodes']
    rollup = (commits[0]['commit']['statusCheckRollup'] if commits else None) or {}
    return p, rollup.get('contexts') or {'nodes': [], 'pageInfo': {'hasNextPage': False}}


def github_checks(nodes: list[dict[str, Any]]) -> tuple[dict[str, str], dict[str, str]]:
    """Return the result and the run id of each check. Names look like in the GitHub UI: 'CI / build (push)'."""
    checks, runs = {}, {}
    # GitHub also lists replaced runs. The newest run wins. Not started yet = newest, cancelled before start = oldest.
    for node in sorted(nodes, key=lambda n: n.get('startedAt') or ('' if n.get('status') == 'COMPLETED' else '~')):
        if node['__typename'] == 'CheckRun':
            run = (node['checkSuite'] or {}).get('workflowRun')
            name = f"{run['workflow']['name']} / {node['name']} ({run['event']})" if run else node['name']
            status = node['conclusion'] if node['status'] == 'COMPLETED' else node['status']
            checks[name] = (status or 'unknown').lower()
        else:
            name = node['context']
            checks[name] = node['state'].lower()
        runs[name] = node['id']
    return checks, runs


def github_snapshot(pr: PR) -> Snapshot:
    p, contexts = github_page(pr, None)
    check_nodes = contexts['nodes']
    while contexts['pageInfo']['hasNextPage']:
        next_p, contexts = github_page(pr, contexts['pageInfo']['endCursor'])
        if next_p['headRefOid'] != p['headRefOid']:
            raise RuntimeError('the PR got a new commit while its checks were read')
        check_nodes = check_nodes + contexts['nodes']
    checks, runs = github_checks(check_nodes)

    comments, threads, votes = {}, {}, {}
    for c in p['comments']['nodes']:
        comments[f"c{c['databaseId']}"] = github_comment(c, 'conversation')
    for r in p['reviews']['nodes']:
        if r['body']:
            comments[f"r{r['databaseId']}"] = github_comment(r, f"review ({r['state'].lower()})")
        if r['state'] in ('APPROVED', 'CHANGES_REQUESTED', 'DISMISSED'):
            votes[login(r)] = r['state'].lower().replace('_', ' ')
    for t in p['reviewThreads']['nodes']:
        threads[t['id']] = 'resolved' if t['isResolved'] else 'open'
        for c in t['comments']['nodes']:
            comments[f"t{c['databaseId']}"] = github_comment(c, t['path'], t['id'])

    return {
        'state': p['state'].lower(),
        'draft': p['isDraft'],
        'head': p['headRefOid'],
        'merge': p['mergeable'].lower(),
        'checks': checks,
        'runs': runs,
        'threads': threads,
        'strangers': strangers_wrote(p),
        'comments': comments,
        'votes': votes,
    }


def azure_snapshot(pr: PR) -> Snapshot:
    base = ['--org', pr['org'], '-o', 'json']
    info = run_json(['az', 'repos', 'pr', 'show', '--id', str(pr['number'])] + base)
    project = info['repository']['project']['name']
    repo_id = info['repository']['id']
    policies = run_json(['az', 'repos', 'pr', 'policy', 'list', '--id', str(pr['number'])] + base)
    raw_threads = run_json([
        'az', 'devops', 'invoke', '--area', 'git', '--resource', 'pullRequestThreads',
        '--route-parameters', f'project={project}', f'repositoryId={repo_id}', f"pullRequestId={pr['number']}",
        '--api-version', '7.1',
    ] + base)

    checks, runs = {}, {}
    for policy in policies:
        config = policy.get('configuration') or {}
        name = (config.get('settings') or {}).get('displayName') or (config.get('type') or {}).get('displayName', '?')
        if name in checks:
            name = f"{name} ({policy.get('evaluationId', '?')[:8]})"
        checks[name] = policy.get('status', 'unknown').lower()
        runs[name] = (policy.get('context') or {}).get('buildId')

    comments, threads = {}, {}
    for t in raw_threads.get('value', []):
        texts = [c for c in t.get('comments', []) if c.get('commentType') == 'text' and not c.get('isDeleted')]
        if t.get('isDeleted') or not texts:
            continue
        path = (t.get('threadContext') or {}).get('filePath') or 'conversation'
        threads[str(t['id'])] = t.get('status') or 'unknown'
        for c in texts:
            author = (c.get('author') or {}).get('displayName', '?')
            comments[f"{t['id']}.{c['id']}"] = comment(
                author, path, c.get('content'), outside=False, thread=str(t['id']))

    votes = {r['displayName']: AZURE_VOTES.get(r.get('vote', 0), str(r.get('vote'))) for r in info.get('reviewers', [])}
    merge = info.get('mergeStatus', 'unknown')
    return {
        'state': AZURE_STATES.get(info['status'], info['status']),
        'draft': info.get('isDraft', False),
        'head': info['lastMergeSourceCommit']['commitId'],
        'merge': 'conflicting' if merge == 'conflicts' else merge.lower(),
        'checks': checks,
        'runs': runs,
        'threads': threads,
        'strangers': False,
        'comments': comments,
        'votes': votes,
    }


def signature(c: dict[str, Any]) -> str:
    return c['author'] + (' [ai]' if c['ai'] else '') + (' [outside]' if c['outside'] else '')


def thread_comments(tid: str, snap: Snapshot) -> list[dict[str, Any]]:
    return [c for c in snap['comments'].values() if c['thread'] == tid]


def thread_tag(tid: str, snap: Snapshot) -> str:
    """Mark a thread in which only people from outside wrote. Our own replies do not count."""
    others = [c for c in thread_comments(tid, snap) if not c['ai']]
    return ' [outside]' if others and all(c['outside'] for c in others) else ''


def format_comment(cid: str, c: dict[str, Any]) -> str:
    thread = f" (thread {c['thread']})" if c['thread'] else ''
    return f"COMMENT {cid} by {signature(c)} on {c['where']}{thread}: {c['text']}"


def keep_known_merge(old: Snapshot, new: Snapshot) -> Snapshot:
    """Keep the last known merge state while the platform calculates a new one."""
    return {**new, 'merge': old['merge']} if new['merge'] in MERGE_UNSETTLED else new


def distrust_bots(new: Snapshot, strangers_before: bool = False) -> Snapshot:
    """A bot can repeat what a person from outside asked it. Once such a person wrote, no bot is trusted.

    This stays true after the person deletes the comment.
    """
    strangers = new['strangers'] or strangers_before
    comments = {
        cid: {**c, 'outside': True, 'ai': False} if strangers and c['bot'] else c
        for cid, c in new['comments'].items()
    }
    return {**new, 'strangers': strangers, 'comments': comments}


def diff(old: Snapshot, new: Snapshot) -> list[str]:
    events = []
    if old['head'] != new['head']:
        events.append(f"NEW COMMIT {new['head'][:8]}")
    if old['draft'] != new['draft']:
        events.append('DRAFT -> ready for review' if not new['draft'] else 'READY -> draft')
    if old['merge'] != new['merge'] and 'conflicting' in (old['merge'], new['merge']):
        events.append(f"MERGE {old['merge']} -> {new['merge']}")
    for name, status in new['checks'].items():
        before = old['checks'].get(name, 'new')
        # A new run (new commit or re-run) with the same bad result is a new failure.
        failed_again = status not in PASSED and old['runs'].get(name) != new['runs'][name]
        if (before != status or failed_again) and status not in PENDING:
            events.append(f"CHECK '{name}' {before} -> {status}")
    for tid, status in new['threads'].items():
        before = old['threads'].get(tid)
        if before and before != status:
            events.append(f'THREAD {tid}{thread_tag(tid, new)} {before} -> {status}')
    for cid, c in new['comments'].items():
        if cid not in old['comments']:
            events.append(format_comment(cid, c))
    for who, vote in new['votes'].items():
        if old['votes'].get(who) != vote:
            events.append(f'VOTE {who} -> {vote}')
    if old['state'] != new['state']:
        events.append(f"PR {old['state']} -> {new['state']}")
    return [one_line(event) for event in events]


def clock(timestamp: float) -> str:
    return time.strftime('%H:%M', time.localtime(timestamp))


def print_baseline(url: str, snap: Snapshot, deadline: float) -> None:
    print(f'BASELINE {url}')
    print(f"state={snap['state']} draft={str(snap['draft']).lower()} head={snap['head'][:8]} merge={snap['merge']}")
    failing = [f"'{n}' {s}" for n, s in snap['checks'].items() if s not in PENDING | PASSED]
    pending = [n for n, s in snap['checks'].items() if s in PENDING]
    print(one_line(f"CHECKS {len(snap['checks'])} total, {len(pending)} pending, failing: {', '.join(failing) or 'none'}"))
    open_threads = [tid for tid, s in snap['threads'].items() if s in ('open', 'active', 'pending')]
    print(f'OPEN THREADS {len(open_threads)}')
    for tid in open_threads:
        for c in thread_comments(tid, snap)[-1:]:
            print('  ' + one_line(f"thread {tid}{thread_tag(tid, snap)}: last by {signature(c)} on {c['where']}: {c['text']}"))
    # Conversation comments and review texts of GitHub have no thread.
    for cid, c in snap['comments'].items():
        if not c['thread'] and not c['ai']:
            print(one_line(format_comment(cid, c)))
    if snap['votes']:
        print(one_line('VOTES ' + ', '.join(f'{who}: {vote}' for who, vote in snap['votes'].items())))
    print(f'WATCHING until {clock(deadline)}')


def poll(take: Callable[[PR], Snapshot], pr: PR) -> Snapshot:
    for attempt in range(1, MAX_FAILURES + 1):
        try:
            return take(pr)
        except (RuntimeError, json.JSONDecodeError, KeyError, TypeError) as error:
            print(f'WARN poll failed ({attempt}/{MAX_FAILURES}): {error}', file=sys.stderr)
            if attempt == MAX_FAILURES:
                print(f'ERROR {error}')
                sys.exit(2)
            time.sleep(10)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('url', help='PR URL (github.com or dev.azure.com / *.visualstudio.com)')
    parser.add_argument('--minutes', type=float, help='watch window from now; sets or extends the deadline (default 60)')
    parser.add_argument('--max-wait', type=float, help='return after this many minutes without changes')
    parser.add_argument('--interval', type=int, default=60, help='seconds between polls (default 60)')
    parser.add_argument('--reset', action='store_true', help='forget the saved state and take a new baseline')
    args = parser.parse_args()

    pr = parse_url(args.url)
    take = github_snapshot if pr['platform'] == 'github' else azure_snapshot
    key = '-'.join(str(v) for k, v in pr.items() if k != 'platform').replace('https://', '').replace('/', '_')
    state_file = Path(tempfile.gettempdir()) / 'scrm-babysit-pr' / f"{pr['platform']}-{key}.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    if args.reset:
        state_file.unlink(missing_ok=True)

    def save(snap: Snapshot, deadline: float) -> None:
        state_file.write_text(json.dumps({'deadline': deadline, 'snapshot': snap}))

    if not state_file.exists():
        deadline = time.time() + (args.minutes or 60) * 60
        snap = distrust_bots(poll(take, pr))
        save(snap, deadline)
        print_baseline(args.url, snap, deadline)
        return

    saved = json.loads(state_file.read_text())
    deadline = time.time() + args.minutes * 60 if args.minutes else saved['deadline']
    previous = {'runs': {}, 'strangers': False, **saved['snapshot']}  # older state files miss these
    started = time.time()
    while True:
        current = keep_known_merge(previous, distrust_bots(poll(take, pr), previous['strangers']))
        events = diff(previous, current)
        save(current, deadline)
        previous = current
        if events:
            print('\n'.join(events))
        if current['state'] != 'open':
            print(f"DONE the PR is {current['state']}")
            return
        if events:
            print(f'WATCHING until {clock(deadline)}')
            return
        if time.time() >= deadline:
            print('DEADLINE reached')
            return
        if args.max_wait is not None and time.time() - started + args.interval >= args.max_wait * 60:
            print('NO CHANGE yet, run again')
            return
        time.sleep(args.interval)


if __name__ == '__main__':
    main()
