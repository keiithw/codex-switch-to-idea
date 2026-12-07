"""Verify that incomplete installation and untrusted hooks cannot be reported as passing."""

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch
import zipfile


source = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('check_install', source / 'check-install.py')
checker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checker)

with tempfile.TemporaryDirectory(prefix='install-check-test-') as directory:
    root = Path(directory)
    runtime = root / 'runtime'
    runtime.mkdir()
    for name in ('Switch-CodexToIdea.ps1', 'Review-CodexBatch.ps1', 'codex-batch-hooks.py',
                 'codex-ding-notify.py', 'setup-hooks.py', 'hook-settings.json'):
        (runtime / name).touch()
    appdata, local = root / 'appdata', root / 'local'
    jar = appdata / 'JetBrains/IntelliJIdea2025.3/plugins/codex-batch-inline-review/lib/plugin.jar'
    jar.parent.mkdir(parents=True)
    xml = '<idea-plugin><version>0.4.4</version><actions><action id="Codex.Batch.LatestInlineReview">' \
          '<keyboard-shortcut first-keystroke="alt shift R"/></action></actions></idea-plugin>'
    with zipfile.ZipFile(jar, 'w') as archive:
        archive.writestr('META-INF/plugin.xml', xml)
    log = local / 'JetBrains/IntelliJIdea2025.3/log/idea.log'
    log.parent.mkdir(parents=True)
    log.write_text('Loaded custom plugins: Codex Batch Inline Review (0.4.3)\n', encoding='utf-8')
    info = {'startup': 'fixture.lnk', 'target': sys.executable,
            'arguments': '-File "' + str(runtime / 'Switch-CodexToIdea.ps1') + '"',
            'listeners': [{'CommandLine': str(runtime / 'Switch-CodexToIdea.ps1')}],
            'ideas': [{'ExecutablePath': 'idea64.exe'}], 'codex': [{'ExecutablePath': 'running-codex.exe'}]}
    events = ['userPromptSubmit', 'preToolUse', 'stop', 'interrupt', 'sessionEnd']
    records = [{'eventName': event, 'enabled': True, 'trustStatus': 'trusted',
                'command': 'python codex-batch-hooks.py'} for event in events]
    records[0]['trustStatus'] = 'untrusted'
    response = {'data': [{'hooks': records, 'errors': []}]}

    def run():
        with patch.dict(os.environ, {'APPDATA': str(appdata), 'LOCALAPPDATA': str(local)}), \
             patch.object(sys, 'argv', ['check-install.py', '--runtime', str(runtime), '--codex-home', str(root)]), \
             patch.object(checker.subprocess, 'check_output', return_value=json.dumps(info).encode()), \
             patch.object(checker, 'hooks_list', return_value=response) as api, \
             contextlib.redirect_stdout(io.StringIO()):
            code = checker.main()
        assert api.call_args.args[0] == 'running-codex.exe'
        report = json.loads((runtime / 'installation-check.json').read_text())
        return code, {item['check']: item['state'] for item in report}

    code, result = run()
    assert code == 0
    assert result['Trust userPromptSubmit'] == 'PENDING'
    assert result['IDEA loaded version'] == 'PENDING'
    assert result['Functional O/D/R and lifecycle test'] == 'PENDING'
    assert result['O/D login startup'] == 'PASS'
    (runtime / 'Review-CodexBatch.ps1').unlink()
    records.append(dict(records[1]))
    code, result = run()
    assert code == 1
    assert result['Review-CodexBatch.ps1'] == 'FAIL'
    assert result['Hook preToolUse'] == 'FAIL'
    print('PASS: live binary preferred, trust and restart pending, missing files and duplicate hooks fail, '
          'functional validation remains pending, report persisted.')
