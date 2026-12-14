"""Verify that a new batch may write while the previous review is still exporting."""

import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time


def wait_for(check, message):
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.1)
    raise AssertionError(message)


source = Path(__file__).resolve().parent
with tempfile.TemporaryDirectory(prefix='codex-async-finish-', ignore_cleanup_errors=True) as temporary:
    root = Path(temporary)
    repo = root / 'repository'
    repo.mkdir()
    runtime = root / 'runtime'
    runtime.mkdir()
    shutil.copyfile(source / 'codex-batch-hooks.py', runtime / 'codex-batch-hooks.py')
    (runtime / 'hook-settings.json').write_text(json.dumps({'powershell': shutil.which('pwsh')}), encoding='utf-8')

    def git(*args):
        subprocess.run(['git', '-C', str(repo), *args], capture_output=True, check=True)

    def hook(*args, payload=None):
        output = subprocess.run([sys.executable, str(runtime / 'codex-batch-hooks.py'), *args],
                                input=json.dumps(payload) if payload else None, capture_output=True,
                                text=True, encoding='utf-8', timeout=35, check=True)
        return json.loads(output.stdout)

    def event(event_name, session):
        response = hook(payload={'hook_event_name': event_name, 'session_id': session, 'turn_id': 'turn',
                                 'cwd': str(repo), 'tool_name': 'Write', 'tool_use_id': session,
                                 'tool_input': {'path': 'probe.txt'}})
        assert 'systemMessage' not in response, response

    def edit(session, text):
        event('PreToolUse', session)
        rows = hook('--status')['turnBatches']
        batch, = [row['batch'] for row in rows if row['session'] == session]
        probe.write_text(text, encoding='utf-8')
        event('PostToolUse', session)
        return runtime / 'review-batches' / batch

    git('init', '-q')
    probe = repo / 'probe.txt'
    probe.write_text('original\n', encoding='utf-8')
    git('add', '.')
    git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'baseline')
    old = edit('first', 'first change\n')
    # Hold the export worker while Stop queues the first review and a second turn records its edit.
    worker_lock = sqlite3.connect(runtime / 'hook-finish-worker.sqlite', timeout=30)
    try:
        worker_lock.execute('BEGIN IMMEDIATE')
        started = time.perf_counter()
        event('Stop', 'first')
        stop_ms = (time.perf_counter() - started) * 1000
        assert any(job['batch'] == old.name and job['pinned'] for job in hook('--status')['pending'])
        new = edit('second', 'second change\n')
        assert new != old and not (old / 'review.json').exists()
        event('Stop', 'second')
        assert {job['batch'] for job in hook('--status')['pending']} == {old.name, new.name}
    finally:
        worker_lock.close()
    wait_for((old / 'review.json').is_file, 'The old review did not finish')
    assert (old / 'after' / 'probe.txt').read_text() == 'first change\n'
    wait_for((new / 'review.json').is_file, 'The new review did not finish')
    assert (new / 'before' / 'probe.txt').read_text() == 'first change\n'
    assert (new / 'after' / 'probe.txt').read_text() == 'second change\n'
    wait_for(lambda: not hook('--status')['pending'], 'The last worker did not drain')
    print(f'PASS: Stop returned in {stop_ms:.0f} ms while export was blocked. Consecutive turns kept separate snapshots.')
