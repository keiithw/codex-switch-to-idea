"""Check notification payloads, title lookup and deduplication with a local fake DWS."""

import concurrent.futures
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile


SOURCE = Path(__file__).resolve().parent
with tempfile.TemporaryDirectory(prefix='codex-ding-test-') as name:
    home = Path(name)
    shutil.copyfile(SOURCE / 'codex-ding-notify.py', home / 'codex-ding-notify.py')
    codex_home = home / 'codex'
    codex_home.mkdir()
    with sqlite3.connect(codex_home / 'state_5.sqlite') as db:
        db.execute('CREATE TABLE threads(id TEXT PRIMARY KEY,title TEXT)')
        db.execute('INSERT INTO threads VALUES(?,?)', ('chat-1', '完成通知钩子测试'))
    db.close()
    fake = home / 'fake-dws.py'
    fake.write_text('''import json, pathlib, sys
home=pathlib.Path(__file__).parent
with (home/'calls.jsonl').open('a',encoding='utf-8') as output:
    output.write(json.dumps(sys.argv[1:])+'\\n')
if (home/'bad-response').exists(): print('not json')
else: print(json.dumps({'success': True,'result': {'openDingId': 'fixture-ding'}}))
''', encoding='utf-8')
    settings = {'codex_home': str(codex_home), 'profile': 'fixture-profile',
                'receiver_open_dingtalk_id': 'fixture-self', 'command_prefix': [sys.executable, str(fake)]}
    (home / 'ding-notify-settings.json').write_text(json.dumps(settings), encoding='utf-8')

    def event(kind='Stop', turn='turn-1', title=None):
        payload = {'hook_event_name': kind, 'session_id': 'chat-1', 'turn_id': turn}
        if title is not None:
            payload['task_name'] = title
        result = subprocess.run([sys.executable, str(home / 'codex-ding-notify.py')],
            input=json.dumps(payload, ensure_ascii=False).encode('utf-8'), capture_output=True)
        return result.returncode, json.loads(result.stdout)

    with concurrent.futures.ThreadPoolExecutor() as executor:
        results = list(executor.map(lambda _: event(), range(4)))
    assert all(code == 0 for code, _ in results), results
    calls = (home / 'calls.jsonl').read_text(encoding='utf-8').splitlines()
    assert len(calls) == 1, calls
    args = json.loads(calls[0])
    assert args[args.index('--content') + 1] == 'Codex 会话《完成通知钩子测试》本轮已完成'
    assert args[args.index('--type') + 1] == 'app'
    assert args[args.index('--users') + 1] == 'fixture-self'
    assert event('Interrupt', 'turn-2')[0] == 0
    assert event('SessionEnd', 'turn-2')[0] == 0
    assert len((home / 'calls.jsonl').read_text().splitlines()) == 1
    assert event('Stop', 'turn-2')[0] == 0
    (home / 'bad-response').touch()
    assert event('Stop', 'turn-3')[0] == 1
    assert event('Stop', 'turn-3')[0] == 0
    assert len((home / 'calls.jsonl').read_text().splitlines()) == 3
    with sqlite3.connect(home / 'ding-notifications.sqlite') as db:
        assert db.execute('SELECT status FROM notifications WHERE turn=?', ('turn-3',)).fetchone()[0] == 'unknown'
    db.close()
    (home / 'bad-response').unlink()
    assert event('Stop', 'turn-utf8', '中文标题验证')[0] == 0
    last_args = json.loads((home / 'calls.jsonl').read_text(encoding='utf-8').splitlines()[-1])
    assert last_args[last_args.index('--content') + 1] == 'Codex 会话《中文标题验证》本轮已完成'
    print('PASS: exact title and self-recipient, app-only mode, concurrent dedupe, subsequent turns, '
          'interrupt/session-end exclusion, unknown-delivery suppression, raw UTF-8 input on Windows.')
