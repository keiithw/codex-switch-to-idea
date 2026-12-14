"""Exercise hook routing and independent turns using disposable Git repositories."""

from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import sqlite3
import subprocess
import sys
import tempfile
import time


HOME = Path(__file__).resolve().parent
SETTINGS = (json.loads((HOME / 'hook-settings.json').read_text(encoding='utf-8-sig'))
            if (HOME / 'hook-settings.json').is_file() else {'powershell': shutil.which('pwsh')})


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args], encoding='utf-8').strip()


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


with tempfile.TemporaryDirectory(prefix='codex-hooks-test-') as temporary:
    root = Path(temporary)
    runtime = root / 'runtime'
    runtime.mkdir()
    for name in ('codex-batch-hooks.py', 'Review-CodexBatch.ps1'):
        shutil.copyfile(HOME / name, runtime / name)
    (runtime / 'hook-settings.json').write_text(json.dumps(SETTINGS), encoding='utf-8')
    workspace = root / 'workspace'
    workspace.mkdir()
    repos = [workspace / 'repo-a', workspace / 'repo-b']
    for repo in repos:
        repo.mkdir()
        git(repo, 'init', '-q')
        (repo / 'Sample.java').write_text('original\n', encoding='utf-8')
        git(repo, 'add', '.')
        git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'baseline')
    index_hashes = [digest(repo / '.git' / 'index') for repo in repos]
    (repos[0] / 'Sample.java').write_text('original\npre-existing\n', encoding='utf-8')

    def event(kind, session, turn, cwd=workspace, tool_name='Bash', arguments=None, tool_id='write'):
        payload = {'hook_event_name': kind, 'session_id': session, 'turn_id': turn, 'cwd': str(cwd),
                   'tool_name': tool_name, 'tool_use_id': tool_id,
                   'tool_input': {'command': 'git add .'} if arguments is None else arguments}
        result = subprocess.run([sys.executable, str(runtime / 'codex-batch-hooks.py')],
                                input=json.dumps(payload), capture_output=True, text=True, timeout=180)
        assert result.returncode == 0, result.stdout + result.stderr
        response = json.loads(result.stdout)
        assert 'systemMessage' not in response, response
        return response

    def state():
        result = subprocess.check_output([sys.executable, str(runtime / 'codex-batch-hooks.py'), '--status'], text=True)
        return json.loads(result)

    def batches():
        return {(row['session'], row['turn'], Path(row['repo'])): row['batch'] for row in state()['turnBatches']}

    def wait_for_pending_reviews(predicate):
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            if predicate(state()):
                return
            time.sleep(0.15)
        raise AssertionError(state())

    # Chat, read-only Shell commands and unselected parent directories create no batches.
    event('UserPromptSubmit', 'reader-chat', 'r1', repos[0])
    event('PreToolUse', 'reader-chat', 'r1', repos[0], arguments={'command': 'git status --short'})
    event('PreToolUse', 'unselected', 't0')
    assert batches() == {}
    event('Stop', 'reader-chat', 'r1')

    # An explicitly selected Shell command records its changes in both repositories.
    subprocess.run([sys.executable, str(runtime / 'codex-batch-hooks.py'),
                    '--select-repositories', 'chat-a', *(str(repo) for repo in repos)], check=True)
    event('PreToolUse', 'chat-a', 't1')
    shell_batches = batches()
    assert set(shell_batches) == {('chat-a', 't1', repo) for repo in repos}
    (repos[0] / 'Sample.java').write_text('original\npre-existing\nchat-a edit\n', encoding='utf-8')
    (repos[1] / 'Sample.java').unlink()
    event('PostToolUse', 'chat-a', 't1')
    event('PostToolUse', 'chat-a', 't1')

    # A patch from the workspace root records only its target repository and turn.
    patch = {'patch': '*** Begin Patch\n*** Add File: repo-a/New File.java\n+class New {}\n*** End Patch'}
    event('PreToolUse', 'chat-b', 't2', tool_name='apply_patch', arguments=patch)
    rows = batches()
    patch_key = ('chat-b', 't2', repos[0])
    patch_batch = rows.pop(patch_key)
    assert rows == shell_batches and patch_batch not in shell_batches.values()
    (repos[0] / 'New File.java').write_text('class New {}\n', encoding='utf-8')
    event('PostToolUse', 'chat-b', 't2', tool_name='apply_patch', arguments=patch)
    event('UserPromptSubmit', 'reader-during-edit', 'r2', repos[0])
    event('Stop', 'chat-a', 't1')
    event('Stop', 'chat-a', 't1')
    event('Stop', 'chat-b', 't1')
    assert batches() == {patch_key: patch_batch}
    event('Stop', 'chat-b', 't2')
    assert batches() == {}
    wait_for_pending_reviews(lambda status: not status['pending'])
    reviews = runtime / 'review-batches'
    assert len(list(reviews.glob('*/review.json'))) == 3
    first = reviews / shell_batches['chat-a', 't1', repos[0]]
    assert (first / 'before' / 'Sample.java').read_text() == 'original\npre-existing\n'
    assert (first / 'after' / 'Sample.java').read_text() == 'original\npre-existing\nchat-a edit\n'
    assert json.loads((first / 'review.json').read_text())['Files'] == ['Sample.java']
    second = reviews / shell_batches['chat-a', 't1', repos[1]]
    assert (second / 'before' / 'Sample.java').read_text() == 'original\n'
    assert not (second / 'after' / 'Sample.java').exists()
    targeted = reviews / patch_batch
    assert json.loads((targeted / 'review.json').read_text())['Files'] == ['New File.java']
    assert (targeted / 'after' / 'New File.java').read_text() == 'class New {}\n'
    event('Stop', 'chat-b', 't2')
    event('PreToolUse', 'chat-b', 't2', repos[0])
    assert batches() == {}

    # A paired tool with no changes produces a no-change marker and preserves useful reviews.
    event('PreToolUse', 'chat-c', 't3', repos[0])
    event('PostToolUse', 'chat-c', 't3', repos[0])
    event('Stop', 'chat-c', 't3', repos[0])
    wait_for_pending_reviews(lambda status: not status['pending'])
    assert len(list(reviews.glob('*/review.json'))) == 3
    assert len(list(reviews.glob('*/no-changes.json'))) == 1

    # Interrupt closes just the interrupted turn and leaves its peer open.
    event('PreToolUse', 'chat-d', 't4', repos[0])
    event('PostToolUse', 'chat-d', 't4', repos[0])
    event('PreToolUse', 'chat-e', 't5', repos[0])
    event('PostToolUse', 'chat-e', 't5', repos[0])
    peer_key = ('chat-e', 't5', repos[0])
    peer_batch = batches()[peer_key]
    event('Interrupt', 'chat-d', 't4', repos[0])
    deadline = time.monotonic() + 30
    while batches() != {peer_key: peer_batch} and time.monotonic() < deadline:
        time.sleep(0.2)
    assert batches() == {peer_key: peer_batch}, 'Interrupt did not close just the interrupted turn'
    event('Stop', 'chat-e', 't5', repos[0])
    wait_for_pending_reviews(lambda status: not status['pending'])
    assert batches() == {}

    def retry_export(repo, batch):
        return subprocess.run([sys.executable, str(runtime / 'codex-batch-hooks.py'),
                               '--retry-export', str(repo), batch], capture_output=True, text=True, timeout=30)

    # Block the manifest rename to test a targeted retry using the original captured source.
    event('PreToolUse', 'chat-f', 't6', repos[0])
    expected_batch = batches()['chat-f', 't6', repos[0]]
    assert retry_export(repos[0], expected_batch).returncode != 0
    (repos[0] / 'Sample.java').write_text('retry edit\n', encoding='utf-8')
    event('PostToolUse', 'chat-f', 't6', repos[0])
    manifest = reviews / expected_batch / 'review.json'
    manifest.mkdir()
    event('Stop', 'chat-f', 't6', repos[0])
    wait_for_pending_reviews(lambda status: any(job['batch'] == expected_batch and job['error']
                                               for job in status['pending']))
    assert batches() == {}
    assert retry_export(repos[0], expected_batch).returncode != 0
    assert retry_export(repos[1], expected_batch).returncode != 0
    manifest.rmdir()

    # Keep another failed job in the queue and edit the live worktree after capture.
    (repos[0] / 'Sample.java').write_text('later edit\n', encoding='utf-8')
    with closing(sqlite3.connect(runtime / 'hook-sessions.sqlite')) as db, db:
        db.execute('INSERT INTO finish_jobs(batch,repo,participants,pinned,error) VALUES(?,?,?,?,?)',
                   ('other-failure', str(repos[1]).lower(), '[]', 1, 'original error'))
    result = retry_export(repos[0], expected_batch)
    assert result.returncode == 0, result.stdout + result.stderr
    remaining, = state()['pending']
    assert remaining['batch'] == 'other-failure' and remaining['error'] == 'original error'
    assert retry_export(repos[0], expected_batch).returncode == 0
    with closing(sqlite3.connect(runtime / 'hook-sessions.sqlite')) as db, db:
        db.execute('DELETE FROM finish_jobs WHERE batch=?', ('other-failure',))
    wait_for_pending_reviews(lambda status: not status['pending'])
    assert json.loads(manifest.read_text())['Files'] == ['Sample.java']
    assert (manifest.parent / 'after' / 'Sample.java').read_text() == 'retry edit\n'
    assert [digest(repo / '.git' / 'index') for repo in repos] == index_hashes
    print('PASS: read-only exclusion, selected and targeted repositories, independent turns, duplicate events, '
          'old-turn Stop, no-change filtering, interrupt, export retry, unchanged real indexes.')
