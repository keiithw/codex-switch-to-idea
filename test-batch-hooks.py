"""Exercise shared-turn membership using real Git snapshots in disposable repositories."""

import concurrent.futures
import hashlib
import json
from pathlib import Path
import shutil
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

    def event(kind, session, turn, cwd=workspace):
        payload = {'hook_event_name': kind, 'session_id': session, 'turn_id': turn, 'cwd': str(cwd), 'tool_name': 'Bash', 'tool_input': {'command': 'git add .'}}
        result = subprocess.run([sys.executable, str(runtime / 'codex-batch-hooks.py')],
                                input=json.dumps(payload), capture_output=True, text=True, timeout=180)
        assert result.returncode == 0, result.stdout + result.stderr
        response = json.loads(result.stdout)
        assert 'systemMessage' not in response, response
        return response

    def state():
        result = subprocess.check_output([sys.executable, str(runtime / 'codex-batch-hooks.py'), '--status'], text=True)
        return json.loads(result)

    def wait_for_pending_reviews(predicate):
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            if predicate(state()):
                return
            time.sleep(0.15)
        raise AssertionError(state())

    # Chat-only and known read-only shell activity never joins the writer list.
    event('UserPromptSubmit', 'reader-chat', 'r1')
    read_result = subprocess.run([sys.executable, str(runtime / 'codex-batch-hooks.py')],
        input=json.dumps({'hook_event_name': 'PreToolUse', 'session_id': 'reader-chat', 'turn_id': 'r1',
                          'cwd': str(workspace), 'tool_name': 'Bash', 'tool_input': {'command': 'git status --short'}}),
        capture_output=True, text=True)
    assert read_result.returncode == 0, read_result.stderr
    assert state()['active'] == []
    event('Stop', 'reader-chat', 'r1')
    # An unselected Shell command at the workspace parent must not open every child repository.
    event('PreToolUse', 'unselected', 't0')
    assert state()['active'] == []
    for session in ('chat-a', 'chat-b', 'chat-c'):
        subprocess.run([sys.executable, str(runtime / 'codex-batch-hooks.py'),
                        '--select-repositories', session, *(str(repo) for repo in repos)], check=True)
    # Two hook processes arrive at once. Both must join the same repository batches.
    with concurrent.futures.ThreadPoolExecutor() as pool:
        list(pool.map(lambda sid: event('PreToolUse', sid, 't1'), ('chat-a', 'chat-b')))
    active = state()['active']
    assert len(active) == 2, active
    assert all(len(row['sessions']) == 2 for row in active), active
    event('UserPromptSubmit', 'reader-during-edit', 'r2')
    assert all(len(row['sessions']) == 2 for row in state()['active'])
    # A targeted patch must join only the repository it edits, even from the workspace root.
    patch_result = subprocess.run([sys.executable, str(runtime / 'codex-batch-hooks.py')],
        input=json.dumps({'hook_event_name': 'PreToolUse', 'session_id': 'patch-chat', 'turn_id': 'p1',
                          'cwd': str(workspace), 'tool_name': 'apply_patch', 'tool_input': {
                              'command': '*** Begin Patch\n*** Add File: repo-a/sub/New.java\n+class New {}\n*** End Patch'}}),
        capture_output=True, text=True)
    assert patch_result.returncode == 0, patch_result.stderr
    assert 'systemMessage' not in json.loads(patch_result.stdout), patch_result.stdout
    rows = state()['active']
    assert sorted(len(row['sessions']) for row in rows) == [2, 3], rows
    event('Stop', 'patch-chat', 'p1')
    event('Stop', 'reader-during-edit', 'r2')
    assert all(len(row['sessions']) == 2 for row in state()['active'])
    original_batches = {row['repo']: row['batch'] for row in active}
    event('PreToolUse', 'chat-b', 't1')
    assert all(len(row['sessions']) == 2 for row in state()['active'])
    (repos[0] / 'Sample.java').write_text('original\npre-existing\nchat-a edit\n', encoding='utf-8')
    (repos[0] / 'New File.java').write_text('new file\n', encoding='utf-8')
    (repos[1] / 'Sample.java').unlink()

    # The first chat ends, but the other chat keeps both batches open.
    event('Stop', 'chat-a', 't1')
    assert all(len(row['sessions']) == 1 for row in state()['active'])
    assert not list((runtime / 'review-batches').glob('*/review.json'))
    event('Stop', 'chat-a', 't1')
    # An earlier turn's Stop must not close a newer turn of the same chat.
    event('PreToolUse', 'chat-b', 't2')
    event('Stop', 'chat-b', 't1')
    assert all([member['turn'] for member in row['sessions']] == ['t2'] for row in state()['active'])
    (repos[0] / 'Sample.java').write_text('original\npre-existing\nchat-a edit\nchat-b edit\n', encoding='utf-8')
    event('Stop', 'chat-b', 't2')
    assert state()['active'] == []
    wait_for_pending_reviews(lambda status: not status['pending'])
    manifests = list((runtime / 'review-batches').glob('*/review.json'))
    assert len(manifests) == 2
    first = runtime / 'review-batches' / original_batches[str(repos[0]).lower()]
    assert (first / 'before' / 'Sample.java').read_text() == 'original\npre-existing\n'
    assert (first / 'after' / 'Sample.java').read_text() == 'original\npre-existing\nchat-a edit\nchat-b edit\n'
    assert not (first / 'before' / 'New File.java').exists()
    assert (first / 'after' / 'New File.java').is_file()
    assert len(json.loads((first / 'hook-sessions.json').read_text())) == 4
    event('Stop', 'chat-b', 't2')
    event('PreToolUse', 'chat-b', 't2')
    assert state()['active'] == []

    # A later unchanged batch closes without replacing the last useful IDEA review batch.
    event('PreToolUse', 'chat-c', 't3')
    event('Stop', 'chat-c', 't3')
    wait_for_pending_reviews(lambda status: not status['pending'])
    assert len(list((runtime / 'review-batches').glob('*/review.json'))) == 2
    assert len(list((runtime / 'review-batches').glob('*/no-changes.json'))) == 2

    # Interrupt returns immediately. The independent worker exits just that turn.
    event('PreToolUse', 'chat-d', 't4', repos[0])
    event('PreToolUse', 'chat-e', 't5', repos[0])
    event('Interrupt', 'chat-d', 't4', repos[0])
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        rows = state()['active']
        if len(rows) == 1 and [item['session'] for item in rows[0]['sessions']] == ['chat-e']:
            break
        time.sleep(0.2)
    else:
        raise AssertionError('Interrupt did not remove the interrupted turn')
    event('Stop', 'chat-e', 't5', repos[0])
    wait_for_pending_reviews(lambda status: not status['pending'])
    assert state()['active'] == []

    # Persist a Finish failure, then retry it from a duplicate Stop without losing the baseline.
    event('PreToolUse', 'chat-f', 't6', repos[0])
    expected_batch = state()['active'][0]['batch']
    settings_path = runtime / 'hook-settings.json'
    settings_path.write_text(json.dumps({'powershell': str(root / 'missing.exe')}), encoding='utf-8')
    event('Stop', 'chat-f', 't6', repos[0])
    wait_for_pending_reviews(lambda status: any(job['batch'] == expected_batch and job['error']
                                               for job in status['pending']))
    assert state()['active'] == []
    settings_path.write_text(json.dumps(SETTINGS), encoding='utf-8')
    event('Stop', 'chat-f', 't6', repos[0])
    wait_for_pending_reviews(lambda status: not status['pending'])
    assert [digest(repo / '.git' / 'index') for repo in repos] == index_hashes
    print('PASS: chat-only exclusion, read-only exclusion, targeted patch roots, concurrent joins, shared baseline, independent repositories, duplicate events, old-turn Stop, '
          'last-participant Finish, multi-file edits, no-change filtering, interrupt, Finish retry, unchanged real indexes.')
