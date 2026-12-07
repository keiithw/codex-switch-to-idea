"""Verify installation, migration and command execution without touching the real Codex configuration."""

import base64
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch


source = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('setup_hooks', source / 'setup-hooks.py')
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)

with tempfile.TemporaryDirectory(prefix='codex-hook-install-') as directory:
    root = Path(directory)
    runtime = root / "runtime 中文's"
    runtime.mkdir()
    codex_home = root / 'codex'
    codex_home.mkdir()
    for name in ('codex-batch-hooks.py', 'Review-CodexBatch.ps1', 'codex-ding-notify.py'):
        shutil.copyfile(source / name, runtime / name)
    agents = codex_home / 'AGENTS.md'
    agents.write_bytes('Keep existing global rules. 保留原规则。\n'.encode('utf-8'))
    original_agents = agents.read_bytes()
    path = codex_home / 'hooks.json'
    other = {'type': 'command', 'command': 'echo unrelated', 'timeout': 15}
    legacy = {'type': 'command', 'command': 'python "old/codex-batch-hooks.py"'}
    path.write_text(json.dumps({'description': 'User hooks', 'hooks': {
        'Stop': [{'hooks': [other, legacy]}]}}), encoding='utf-8')
    powershell = Path(shutil.which('pwsh'))
    setup.configure(codex_home, runtime, powershell)
    result = json.loads(path.read_text())
    assert result['description'] == 'User hooks'
    assert result['hooks']['Stop'][0]['hooks'] == [other]
    assert len(result['hooks']['Stop']) == 2
    assert agents.read_bytes() == original_agents
    assert len(list(codex_home.glob('hooks.json.*.bak'))) == 1
    installed = path.read_bytes()
    setup.configure(codex_home, runtime, powershell)
    assert path.read_bytes() == installed
    assert len(list(codex_home.glob('hooks.json.*.bak'))) == 1

    # The actual generated command must work with Unicode, spaces and quotes in the script path.
    command = result['hooks']['UserPromptSubmit'][0]['hooks'][0]['command']
    payload = {'hook_event_name': 'UserPromptSubmit', 'session_id': 'fixture-chat',
               'turn_id': 'fixture-turn', 'cwd': str(root)}
    process = subprocess.run(command, shell=True, input=json.dumps(payload).encode('utf-8'),
                             capture_output=True, timeout=30)
    assert process.returncode == 0, process.stderr
    output = json.loads(process.stdout)
    assert output['hookSpecificOutput']['hookEventName'] == 'UserPromptSubmit'

    # EnableDing resolves the current account via read-only calls and writes no credentials.
    replies = [
        subprocess.CompletedProcess([], 0, stdout=json.dumps({'currentProfile': 'corp:self'}).encode()),
        subprocess.CompletedProcess([], 0, stdout=json.dumps({'success': True, 'result': [
            {'orgEmployeeModel': {'openDingTalkId': 'fixture-self'}}]}).encode())]
    with patch.object(setup.subprocess, 'run', side_effect=replies) as run:
        setup.configure(codex_home, runtime, powershell, True, Path('dws.exe'))
        assert run.call_count == 2
    settings = json.loads((runtime / 'ding-notify-settings.json').read_text())
    assert settings['receiver_open_dingtalk_id'] == 'fixture-self'
    result = json.loads(path.read_text())
    assert len(result['hooks']['Stop']) == 3
    assert agents.read_bytes() == original_agents
    assert 'trust' not in path.read_text().lower()
    print('PASS: legacy migration, unrelated hooks preserved, AGENTS.md untouched, backups, idempotency, '
          'encoded Windows command with Unicode/quoted paths, optional self-only Ding, no automatic trust.')
