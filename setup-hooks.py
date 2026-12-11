"""Install local Codex hooks without modifying AGENTS.md or trusting commands on the user's behalf."""

import argparse
import base64
import json
from pathlib import Path
import shutil
import subprocess
import sys
import uuid


def write_json(path, value):
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=True, indent=2) + '\n', encoding='utf-8')
    temporary.replace(path)


def hook_command(script):
    # An encoded PowerShell invocation preserves paths containing spaces, quotes or non-ASCII characters.
    quote = lambda value: "'" + str(value).replace("'", "''") + "'"
    body = f'& {quote(sys.executable)} -X utf8 {quote(script)}; exit $LASTEXITCODE'
    encoded = base64.b64encode(body.encode('utf-16le')).decode('ascii')
    return 'powershell.exe -NoProfile -NonInteractive -EncodedCommand ' + encoded


def configure(codex_home, runtime, powershell, enable_ding=False, dws=None):
    codex_home = codex_home.resolve()
    runtime = runtime.resolve()
    codex_home.mkdir(parents=True, exist_ok=True)
    for name in ('codex-batch-hooks.py', 'Review-CodexBatch.ps1'):
        if not (runtime / name).is_file():
            raise FileNotFoundError(name)
    write_json(runtime / 'hook-settings.json', {
        'powershell': str(powershell.resolve()),
        'python': str(Path(sys.executable).resolve()),
    })
    path = codex_home / 'hooks.json'
    config = json.loads(path.read_text(encoding='utf-8-sig')) if path.exists() else {}
    hooks = config.setdefault('hooks', {})
    marker = 'codex-switch-to-idea:shared-batch'
    command = hook_command(runtime / 'codex-batch-hooks.py')
    events = ('UserPromptSubmit', 'PreToolUse', 'PostToolUse', 'Stop', 'Interrupt', 'SessionEnd')
    for event in events:
        # Preserve unrelated handlers, including handlers sharing a matcher group with an older install.
        groups = []
        for old in hooks.get(event, []):
            remaining = [handler for handler in old.get('hooks', []) if
                         handler.get('statusMessage') != marker and
                         'codex-batch-hooks.py' not in handler.get('command', '')]
            if remaining:
                groups.append(dict(old, hooks=remaining))
        group = {'hooks': [{'type': 'command', 'command': command,
                 'timeout': 3 if event in ('Interrupt', 'SessionEnd') else 600,
                 'statusMessage': marker}]}
        if event == 'PreToolUse':
            group['matcher'] = '^(Bash|exec_command|apply_patch|Edit|Write)$'
        if event == 'PostToolUse':
            group['matcher'] = '^(Bash|exec_command|apply_patch|Edit|Write)$'
        hooks[event] = groups + [group]
    if enable_ding:
        if not dws or not (runtime / 'codex-ding-notify.py').is_file():
            raise ValueError('DWS and codex-ding-notify.py are required for -EnableDing')
        # Explicit -EnableDing authorizes notifications to the currently logged-in user only.
        def query(*args):
            process = subprocess.run([str(dws), *args], capture_output=True, timeout=45, check=True)
            return json.loads(process.stdout.decode('utf-8-sig'))
        profiles = query('profile', 'list')
        selected = profiles['currentProfile']
        own = query('contact', 'user', 'get-self', '--profile', selected)
        if own.get('success') is not True:
            raise ValueError('DWS could not resolve the logged-in user')
        users = [entry['orgEmployeeModel']['openDingTalkId'] for entry in own['result']]
        if len(users) != 1:
            raise ValueError('DWS did not return exactly one current user')
        write_json(runtime / 'ding-notify-settings.json', {
            'command_prefix': [str(dws)], 'profile': selected,
            'receiver_open_dingtalk_id': users[0], 'codex_home': str(codex_home)})
        ding_marker = 'codex-switch-to-idea:completion-ding'
        groups = []
        for group in hooks['Stop']:
            remaining = [handler for handler in group.get('hooks', []) if
                         handler.get('statusMessage') != ding_marker and
                         'codex-ding-notify.py' not in handler.get('command', '')]
            if remaining:
                groups.append(dict(group, hooks=remaining))
        hooks['Stop'] = groups + [{'hooks': [{'type': 'command',
            'command': hook_command(runtime / 'codex-ding-notify.py'),
            'timeout': 60, 'statusMessage': ding_marker}]}]
    serialized = json.dumps(config, ensure_ascii=True, indent=2) + '\n'
    if not path.exists() or path.read_text(encoding='utf-8-sig') != serialized:
        if path.exists():
            backup = path.with_name(path.name + '.' + uuid.uuid4().hex + '.bak')
            shutil.copyfile(path, backup)
        write_json(path, config)
    print('Hooks installed: ' + str(path))
    print('Required: Codex Settings > Hooks, or CLI /hooks. Review and trust the new commands.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--codex-home', type=Path, required=True)
    parser.add_argument('--runtime', type=Path, required=True)
    parser.add_argument('--powershell', type=Path, required=True)
    parser.add_argument('--enable-ding', action='store_true')
    parser.add_argument('--dws', type=Path)
    arguments = parser.parse_args()
    configure(arguments.codex_home, arguments.runtime, arguments.powershell, arguments.enable_ding, arguments.dws)
