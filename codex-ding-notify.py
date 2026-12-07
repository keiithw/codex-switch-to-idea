"""Send one personal in-app DING per completed Codex chat turn."""

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import uuid


def connect(home):
    home.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(home / 'ding-notifications.sqlite', timeout=30)
    db.row_factory = sqlite3.Row
    db.execute('''CREATE TABLE IF NOT EXISTS notifications (
        event_key TEXT PRIMARY KEY, session TEXT NOT NULL, turn TEXT NOT NULL,
        title TEXT NOT NULL, status TEXT NOT NULL, created TEXT NOT NULL,
        ding_id TEXT, error TEXT
    )''')
    db.commit()
    return db


def title_for(payload, settings):
    title = payload.get('task_name') or payload.get('session_name')
    if not title:
        # Read only the requested thread's title. Never transmit prompt, transcript or response text.
        home = Path(settings['codex_home'])
        for path in sorted(home.glob('state_*.sqlite'), key=lambda value: value.stat().st_mtime, reverse=True):
            try:
                with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=3)) as db:
                    row = db.execute('SELECT title FROM threads WHERE id=?', (payload['session_id'],)).fetchone()
                    if row and row[0]:
                        title = row[0]
                        break
            except sqlite3.Error:
                continue
    if not title:
        title = 'Codex ' + payload['session_id'][:12]
    return ' '.join(str(title).split())[:160]


def notify(home, settings, payload):
    if payload.get('hook_event_name') != 'Stop' or payload.get('agent_id'):
        return {'ignored': True}
    session, turn = payload.get('session_id'), payload.get('turn_id')
    if not isinstance(session, str) or not session or not isinstance(turn, str) or not turn:
        raise ValueError('Stop notification requires session_id and turn_id')
    key = hashlib.sha256(json.dumps([session, turn]).encode()).hexdigest()
    title = title_for(payload, settings)
    with closing(connect(home)) as db:
        # Reserve before sending, so concurrent or repeated Stop hooks cannot send twice.
        inserted = db.execute('INSERT OR IGNORE INTO notifications(event_key,session,turn,title,status,created) '
                              'VALUES(?,?,?,?,?,?)', (key, session, turn, title, 'sending',
                              time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))).rowcount
        db.commit()
        if not inserted:
            row = db.execute('SELECT status,ding_id FROM notifications WHERE event_key=?', (key,)).fetchone()
            return {'duplicate': True, 'status': row['status'], 'ding_id': row['ding_id']}

        content = f'Codex 会话《{title}》本轮已完成'
        command = settings['command_prefix'] + ['ding', 'message', 'send-personal',
            '--users', settings['receiver_open_dingtalk_id'], '--content', content,
            '--type', 'app', '--uuid', str(uuid.uuid5(uuid.NAMESPACE_URL, 'codex-stop:' + key)),
            '--profile', settings['profile'], '--timeout', '30', '--yes']
        state, ding_id, error = 'unknown', None, None
        try:
            result = subprocess.run(command, capture_output=True, timeout=45,
                                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
            response = json.loads(result.stdout.decode('utf-8-sig'))
            if not isinstance(response, dict) or not isinstance(response.get('result', {}), dict):
                raise ValueError('Unexpected DWS response shape')
            ding_id = (response.get('result') or {}).get('openDingId')
            if result.returncode == 0 and response.get('success') is True and ding_id:
                state = 'sent'
            else:
                # Persist uncertain or failed delivery without blind retries.
                error = 'DWS did not confirm a successful DING with openDingId.'
                if response.get('success') is False:
                    state = 'failed'
        except (OSError, subprocess.TimeoutExpired, ValueError) as failure:
            error = type(failure).__name__ + ': send outcome was not confirmed'
        db.execute('UPDATE notifications SET status=?,ding_id=?,error=? WHERE event_key=?',
                   (state, ding_id, error, key))
        db.commit()
        if state != 'sent':
            raise RuntimeError(error)
        return {'status': state, 'ding_id': ding_id}


def main():
    # Codex writes UTF-8 JSON even when Windows' default console encoding is GBK.
    sys.stdin.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser()
    parser.add_argument('--home', type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument('--status', action='store_true')
    args = parser.parse_args()
    home = args.home.resolve()
    if args.status:
        with closing(connect(home)) as db:
            rows = [dict(row) for row in db.execute('SELECT * FROM notifications ORDER BY created DESC LIMIT 20')]
        print(json.dumps(rows, ensure_ascii=True, indent=2))
        return
    settings = json.loads((home / 'ding-notify-settings.json').read_text(encoding='utf-8-sig'))
    notify(home, settings, json.load(sys.stdin))
    print('{}')


if __name__ == '__main__':
    try:
        main()
    except Exception as failure:
        print(json.dumps({'systemMessage': 'Codex completion DING failed: ' + str(failure)}))
        sys.exit(1)
