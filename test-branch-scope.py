"""Verify branch boundaries for turn reviews and standalone snapshots."""

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time


HOME = Path(__file__).resolve().parent
with tempfile.TemporaryDirectory(prefix='codex-branch-test-') as temporary:
    root = Path(temporary)
    repo, runtime = root / 'repo', root / 'runtime'
    repo.mkdir()
    runtime.mkdir()
    for name in ('codex-batch-hooks.py', 'Review-CodexBatch.ps1'):
        shutil.copyfile(HOME / name, runtime / name)
    (runtime / 'hook-settings.json').write_text(json.dumps({'powershell': shutil.which('pwsh')}), encoding='utf-8')

    def git(*args):
        return subprocess.check_output(['git', '-C', str(repo), *args], stderr=subprocess.DEVNULL, text=True).strip()

    def commit(message):
        git('add', '.')
        git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', message)

    def event(kind, session, turn, command='git add .', tool='write'):
        payload = {'hook_event_name': kind, 'session_id': session, 'turn_id': turn, 'cwd': str(repo),
                   'tool_name': 'Bash', 'tool_use_id': tool, 'tool_input': {'command': command}}
        result = subprocess.run([sys.executable, '-X', 'utf8', str(runtime / 'codex-batch-hooks.py')],
                                input=json.dumps(payload), capture_output=True, text=True, timeout=90)
        assert result.returncode == 0, result.stderr + result.stdout
        response = json.loads(result.stdout)
        assert 'systemMessage' not in response, response
        return response

    def active():
        result = subprocess.check_output([sys.executable, '-X', 'utf8', str(runtime / 'codex-batch-hooks.py'), '--status'], text=True)
        return json.loads(result)['turnBatches']

    def review(batch):
        manifest = batch / 'review.json'
        deadline = time.monotonic() + 45
        while not manifest.is_file() and time.monotonic() < deadline:
            time.sleep(0.15)
        return json.loads(manifest.read_text(encoding='utf-8-sig'))

    def export(action, batch):
        return subprocess.run([shutil.which('pwsh'), '-NoProfile', '-NonInteractive', '-File',
            str(runtime / 'Review-CodexBatch.ps1'), action, str(repo), batch], capture_output=True, timeout=90)

    git('init', '-q', '-b', 'main')
    source = repo / 'Sample.java'
    source.write_text('baseline\n', encoding='utf-8')
    commit('baseline')
    git('checkout', '-qb', 'feature')
    for index in range(40):
        (repo / f'BranchOnly{index}.java').write_text('// branch history\n', encoding='utf-8')
    commit('feature history')
    git('checkout', '-q', 'main')

    # A pure checkout or switch is not mistaken for a code edit; checkout -- file remains an edit.
    event('PreToolUse', 'switcher', 's1', 'git checkout feature')
    assert active() == []
    event('PreToolUse', 'switcher', 's1', 'git switch feature')
    assert active() == []
    event('PreToolUse', 'writer-a', 'a1', 'git checkout -- Sample.java')
    old = runtime / 'review-batches' / active()[0]['batch']
    source.write_text('baseline\nold-branch edit carried by Git\n', encoding='utf-8')
    event('PostToolUse', 'writer-a', 'a1')
    git('checkout', '-q', 'feature')
    index_before = hashlib.sha256((repo / '.git' / 'index').read_bytes()).hexdigest()

    # The next write starts a new branch batch and exports only the old branch's captured edit.
    event('PreToolUse', 'writer-a', 'a1', tool='feature-write')
    row, = active()
    new = runtime / 'review-batches' / row['batch']
    assert new != old and row['session'] == 'writer-a' and row['turn'] == 'a1'
    baseline = json.loads((new / 'baseline.json').read_text(encoding='utf-8-sig'))
    assert baseline['Branch'] == 'feature' and baseline['Head'] == git('rev-parse', 'HEAD')
    source.write_text('baseline\nold-branch edit carried by Git\nnew-branch edit\n', encoding='utf-8')
    event('PostToolUse', 'writer-a', 'a1', tool='feature-write')
    event('Stop', 'writer-a', 'a1')
    old_review, new_review = review(old), review(new)
    assert old_review['Branch'] == 'main' and new_review['Branch'] == 'feature'
    assert old_review['Files'] == new_review['Files'] == ['Sample.java']
    assert not old_review['Conflicts'] and not new_review['Conflicts']
    old_after = (old / 'after' / 'Sample.java').read_text()
    assert old_after == 'baseline\nold-branch edit carried by Git\n'
    assert (new / 'before' / 'Sample.java').read_text() == old_after
    assert (new / 'after' / 'Sample.java').read_text() == old_after + 'new-branch edit\n'
    assert hashlib.sha256((repo / '.git' / 'index').read_bytes()).hexdigest() == index_before

    # Standalone Finish rejects a branch switch even if no second PreToolUse observed it.
    commit('save fixture edits')
    assert export('Start', 'direct-switch').returncode == 0
    git('checkout', '-q', 'main')
    assert export('Finish', 'direct-switch').returncode != 0
    assert not (runtime / 'review-batches' / 'direct-switch' / 'review.json').exists()

    # Ordinary commits on the same branch remain reviewable.
    assert export('Start', 'normal-commit').returncode == 0
    source.write_text('same-branch committed change\n', encoding='utf-8')
    commit('normal commit')
    assert export('Finish', 'normal-commit').returncode == 0
    normal = json.loads((runtime / 'review-batches' / 'normal-commit' / 'review.json').read_text(encoding='utf-8-sig'))
    assert normal['Files'] == ['Sample.java']

    # A reset to older history on the same branch is rejected.
    assert export('Start', 'history-reset').returncode == 0
    git('reset', '--hard', 'HEAD~1')
    assert export('Finish', 'history-reset').returncode != 0

    # Legacy metadata cannot be silently assigned the current branch after the fact.
    assert export('Start', 'legacy').returncode == 0
    legacy = runtime / 'review-batches' / 'legacy'
    value = json.loads((legacy / 'baseline.json').read_text(encoding='utf-8-sig'))
    del value['Branch']
    del value['Head']
    (legacy / 'baseline.json').write_text(json.dumps(value), encoding='utf-8')
    assert export('Finish', 'legacy').returncode != 0
    git('checkout', '--detach', '-q', 'HEAD')
    assert export('Start', 'detached').returncode == 0
    git('checkout', '--detach', '-q', 'feature')
    assert export('Finish', 'detached').returncode != 0
    print('PASS: pure checkout exclusion, file checkout detection, separate branch reviews, '
          'branch-only files excluded, direct Finish guard, ordinary commits allowed, '
          'history reset rejected, legacy/detached identity rejected, index untouched by snapshots.')
