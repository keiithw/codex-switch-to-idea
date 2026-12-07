"""Read-only installation diagnostics. Never trusts hooks or sends notifications."""

import argparse
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import threading
import zipfile
import xml.etree.ElementTree as ET


def hooks_list(binary, home, cwd):
    env = dict(os.environ, CODEX_HOME=str(home))
    process = subprocess.Popen([binary, 'app-server'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, encoding='utf-8', env=env)
    replies = queue.Queue()

    def receive():
        for line in process.stdout:
            try:
                replies.put(json.loads(line))
            except ValueError:
                pass

    threading.Thread(target=receive, daemon=True).start()

    def call(identifier, method, params):
        process.stdin.write(json.dumps({'id': identifier, 'method': method, 'params': params}) + '\n')
        process.stdin.flush()
        while True:
            message = replies.get(timeout=30)
            if message.get('id') == identifier:
                if 'error' in message:
                    raise RuntimeError(str(message['error']))
                return message['result']

    try:
        call(1, 'initialize', {'clientInfo': {'name': 'codex_install_check', 'version': '1'},
                              'capabilities': {'experimentalApi': True}})
        return call(2, 'hooks/list', {'cwds': [str(cwd)]})
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--runtime', type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument('--codex-home', type=Path, default=Path(os.getenv('CODEX_HOME', str(Path.home() / '.codex'))))
    parser.add_argument('--codex')
    parser.add_argument('--cwd', type=Path, default=Path.cwd())
    args = parser.parse_args()
    root = args.runtime.resolve()
    results = []

    def report(name, state, detail):
        results.append({'check': name, 'state': state, 'detail': detail})
        print(f'[{state}] {name}: {detail}')

    for name in ('Switch-CodexToIdea.ps1', 'Review-CodexBatch.ps1', 'codex-batch-hooks.py',
                 'codex-ding-notify.py', 'setup-hooks.py', 'hook-settings.json'):
        report(name, 'PASS' if (root / name).is_file() else 'FAIL', str(root / name))
    for name in ('git', 'pwsh'):
        binary = shutil.which(name)
        report(name, 'PASS' if binary else 'FAIL', binary or 'Install dependency and add it to PATH.')
    report('Python', 'PASS' if sys.version_info >= (3, 10) else 'FAIL', sys.executable)

    # Inspect shortcut targets and live processes without sending keys or changing user settings.
    probe = r'''
$ErrorActionPreference='Stop'
$link=Join-Path ([Environment]::GetFolderPath('Startup')) 'Start Codex to IDEA.lnk'
$target=$null;$arguments=$null
if(Test-Path -LiteralPath $link){$s=(New-Object -ComObject WScript.Shell).CreateShortcut($link);$target=$s.TargetPath;$arguments=$s.Arguments}
$listeners=@(Get-CimInstance Win32_Process -Filter "name='powershell.exe'" | Where-Object {$_.CommandLine -like '*-File*Switch-CodexToIdea.ps1*'} | Select-Object ProcessId,CommandLine)
$ideas=@(Get-CimInstance Win32_Process -Filter "name='idea64.exe'" | Select-Object ExecutablePath)
$codex=@(Get-CimInstance Win32_Process -Filter "name='codex.exe'" | Select-Object ExecutablePath)
@{startup=$link;target=$target;arguments=$arguments;listeners=$listeners;ideas=$ideas;codex=$codex} | ConvertTo-Json -Depth 5 -Compress
'''
    info = {}
    try:
        output = subprocess.check_output(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', probe], timeout=30)
        info = json.loads(output.decode('utf-8-sig'))
        valid = (info['arguments'] and str(root / 'Switch-CodexToIdea.ps1').lower() in info['arguments'].lower()
                 and info['target'] and Path(info['target']).is_file())
        report('O/D login startup', 'PASS' if valid else 'FAIL', info['startup'])
        matching = [item for item in info['listeners'] if str(root / 'Switch-CodexToIdea.ps1').lower() in item['CommandLine'].lower()]
        report('O/D listener', 'PASS' if len(matching) == 1 else 'FAIL', f'{len(matching)} matching processes')
        log = root / 'startup-error.log'
        report('O/D startup log', 'WARN' if log.exists() and log.stat().st_size else 'PASS',
               'Log contains errors; inspect startup-error.log.' if log.exists() and log.stat().st_size else 'No startup errors recorded.')
        report('IDEA running', 'PASS' if info['ideas'] else 'PENDING',
               'Running.' if info['ideas'] else 'Start IDEA before O/D/R functional checks.')
    except Exception as error:
        report('Windows process/startup probe', 'WARN', type(error).__name__)

    installed = []
    for jar in (Path(os.environ['APPDATA']) / 'JetBrains').glob('*/plugins/codex-batch-inline-review/lib/*.jar'):
        try:
            with zipfile.ZipFile(jar) as archive:
                xml = ET.fromstring(archive.read('META-INF/plugin.xml'))
                action = xml.find("./actions/action[@id='Codex.Batch.LatestInlineReview']")
                shortcut = action.find('keyboard-shortcut') if action is not None else None
                binding = shortcut.get('first-keystroke') if shortcut is not None else None
                version = xml.findtext('version')
                installed.append((jar, version))
                report('IDEA plugin / R registration', 'PASS' if binding == 'alt shift R' else 'FAIL',
                       f'{jar}: version {version}, binding {binding}')
                log = Path(os.environ['LOCALAPPDATA']) / 'JetBrains' / jar.parents[3].name / 'log' / 'idea.log'
                if log.exists():
                    with log.open('rb') as stream:
                        stream.seek(max(0, log.stat().st_size - 4_000_000))
                        lines = stream.read().decode('utf-8', errors='replace').splitlines()
                    loaded = [line for line in lines if 'Loaded custom plugins:' in line]
                    active = loaded and f'Codex Batch Inline Review ({version})' in loaded[-1]
                    report('IDEA loaded version', 'PASS' if active else 'PENDING',
                           f'Restart IDEA to load {version}.' if not active else version)
        except Exception as error:
            report('IDEA plugin archive', 'FAIL', str(jar) + ': ' + type(error).__name__)
    if not installed:
        report('IDEA plugin / R', 'PENDING', 'Install the plugin ZIP from disk, then restart IDEA.')

    binaries = [args.codex] if args.codex else list(dict.fromkeys(
        [item['ExecutablePath'] for item in info.get('codex', []) if item.get('ExecutablePath')]
        + [value for value in [shutil.which('codex')] if value]))
    required = {'userPromptSubmit', 'preToolUse', 'stop', 'interrupt', 'sessionEnd'}
    try:
        if not binaries:
            raise FileNotFoundError('Codex binary not found. Start Codex or use --codex <path>.')
        errors = []
        data = None
        for binary in binaries:
            try:
                data = hooks_list(binary, args.codex_home, args.cwd)
                report('Codex hook API', 'PASS', binary)
                break
            except Exception as error:
                errors.append(str(error)[:180])
        if data is None:
            raise RuntimeError('No candidate supports hooks/list. ' + ' | '.join(errors))
        records = data.get('data', [])
        if not records:
            raise ValueError('No hook configuration returned.')
        own = [hook for row in records for hook in row.get('hooks', []) if
               'codex-batch-hooks.py' in hook.get('command', '') or
               hook.get('statusMessage') == 'codex-switch-to-idea:shared-batch']
        for event in sorted(required):
            matches = [hook for hook in own if hook['eventName'] == event]
            valid = len(matches) == 1 and matches[0].get('enabled')
            report('Hook ' + event, 'PASS' if valid else 'FAIL',
                   f'{len(matches)} handlers; expected one enabled handler.')
            if valid:
                trusted = matches[0].get('trustStatus') == 'trusted'
                report('Trust ' + event, 'PASS' if trusted else 'PENDING',
                       matches[0].get('trustStatus', 'unknown') + '; use Codex Settings > Hooks to review.')
        for row in records:
            for error in row.get('errors', []):
                report('Codex hook config error', 'FAIL', str(error))
        ding = [hook for row in records for hook in row.get('hooks', []) if
                'codex-ding-notify.py' in hook.get('command', '') or
                hook.get('statusMessage') == 'codex-switch-to-idea:completion-ding']
        if ding:
            ready = len(ding) == 1 and ding[0].get('enabled') and ding[0].get('trustStatus') == 'trusted'
            report('Optional Ding hook', 'PASS' if ready else 'PENDING', 'Configured; trust required if pending.')
            report('Ding local settings', 'PASS' if (root / 'ding-notify-settings.json').is_file() else 'FAIL',
                   'No DING is sent by this diagnostic.')
        else:
            report('Optional Ding hook', 'SKIP', 'Not enabled.')
    except Exception as error:
        report('Codex hook discovery/trust', 'PENDING', str(error))

    # Dynamic key interception and hook delivery require real UI/events; do not claim these from file checks.
    report('Functional O/D/R and lifecycle test', 'PENDING',
           'Follow INSTALL-CHECK.md: hover O, snapshot D, inline R, two overlapping writers, and verify rollback.')
    report_path = root / 'installation-check.json'
    report_path.write_text(json.dumps(results, ensure_ascii=True, indent=2), encoding='utf-8')
    print('Report: ' + str(report_path))
    return 1 if any(item['state'] == 'FAIL' for item in results) else 0


if __name__ == '__main__':
    sys.exit(main())
