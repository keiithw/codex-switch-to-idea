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
    script = (source / 'Review-CodexBatch.ps1').read_text(encoding='utf-8-sig')
    gate = """$ErrorActionPreference = 'Stop'
if ($Action -eq 'Export' -and !(Test-Path (Join-Path $PSScriptRoot 'export-release'))) {
    New-Item -ItemType File -Path (Join-Path $PSScriptRoot 'export-entered') -Force | Out-Null
    while (!(Test-Path (Join-Path $PSScriptRoot 'export-release'))) { Start-Sleep -Milliseconds 50 }
}
"""
    (runtime / 'Review-CodexBatch.ps1').write_text(
        script.replace("$ErrorActionPreference = 'Stop'", gate, 1), encoding='utf-8')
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
                                 'cwd': str(repo), 'tool_name': 'Bash', 'tool_input': {'command': 'git add .'}})
        assert 'systemMessage' not in response, response

    git('init', '-q')
    probe = repo / 'probe.txt'
    probe.write_text('original\n', encoding='utf-8')
    git('add', '.')
    git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'baseline')
    event('PreToolUse', 'first')
    old = runtime / 'review-batches' / hook('--status')['active'][0]['batch']
    probe.write_text('first change\n', encoding='utf-8')

    try:
        started = time.perf_counter()
        event('Stop', 'first')
        stop_ms = (time.perf_counter() - started) * 1000
        assert not (old / 'review.json').exists(), 'Stop waited for the old batch to finish exporting'
        wait_for((runtime / 'export-entered').exists, 'The background worker did not enter Export')
        event('PreToolUse', 'second')
        new = runtime / 'review-batches' / hook('--status')['active'][0]['batch']
        assert new != old and not (old / 'review.json').exists(), 'Second writer waited for Export'
        probe.write_text('second change\n', encoding='utf-8')
    finally:
        (runtime / 'export-release').touch()
    wait_for((old / 'review.json').is_file, 'The old review did not finish')
    assert (old / 'after' / 'probe.txt').read_text() == 'first change\n'
    event('Stop', 'second')
    wait_for((new / 'review.json').is_file, 'The new review did not finish')
    assert (new / 'before' / 'probe.txt').read_text() == 'first change\n'
    assert (new / 'after' / 'probe.txt').read_text() == 'second change\n'
    event('PreToolUse', 'third')
    third = runtime / 'review-batches' / hook('--status')['active'][0]['batch']
    probe.write_text('third change\n', encoding='utf-8')

    # Delay the worker before pinning. The next writer must pin the old tree itself.
    worker_lock = sqlite3.connect(runtime / 'hook-finish-worker.sqlite', timeout=30)
    try:
        worker_lock.execute('BEGIN IMMEDIATE')
        event('Stop', 'third')
        assert not (third / 'pending-finish.json').exists()
        event('PreToolUse', 'fourth')
        fourth = runtime / 'review-batches' / hook('--status')['active'][0]['batch']
        assert fourth != third and (third / 'pending-finish.json').is_file()
        probe.write_text('fourth change\n', encoding='utf-8')
    finally:
        worker_lock.close()
    wait_for((third / 'review.json').is_file, 'The third review did not finish')
    assert (third / 'after' / 'probe.txt').read_text() == 'third change\n'
    event('Stop', 'fourth')
    wait_for(lambda: not hook('--status')['pending'], 'The last worker did not drain')
    assert (fourth / 'before' / 'probe.txt').read_text() == 'third change\n'
    assert (fourth / 'after' / 'probe.txt').read_text() == 'fourth change\n'
    print(f'PASS: Stop returned in {stop_ms:.0f} ms during blocked export. Both pin orders isolate consecutive batches.')
