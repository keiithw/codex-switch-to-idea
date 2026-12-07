"""Coordinate repository snapshots across overlapping Codex chat turns.

SQLite's transaction lock serializes membership changes and snapshot commands.
Only IDs, paths and lifecycle events are persisted, never prompt contents.
"""

import argparse
import hashlib
import json
import os
import re
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import time
import uuid


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def connect(home):
    home.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(home / 'hook-sessions.sqlite', timeout=300)
    db.row_factory = sqlite3.Row
    db.executescript('''
        CREATE TABLE IF NOT EXISTS batches (
            repo TEXT PRIMARY KEY, batch TEXT NOT NULL, started TEXT NOT NULL,
            phase TEXT NOT NULL DEFAULT 'recording', error TEXT
        );
        CREATE TABLE IF NOT EXISTS members (
            repo TEXT NOT NULL, session TEXT NOT NULL, turn TEXT NOT NULL,
            entered TEXT NOT NULL, exited TEXT, reason TEXT,
            PRIMARY KEY (repo, session, turn)
        );
        CREATE TABLE IF NOT EXISTS closed_turns (
            session TEXT NOT NULL, turn TEXT NOT NULL, PRIMARY KEY (session, turn)
        );
        CREATE TABLE IF NOT EXISTS history (
            id INTEGER PRIMARY KEY, at TEXT NOT NULL, event TEXT NOT NULL,
            repo TEXT, batch TEXT, session TEXT, turn TEXT, detail TEXT
        );
    ''')
    return db


def audit(db, event, repo=None, batch=None, session=None, turn=None, detail=None):
    db.execute('INSERT INTO history(at,event,repo,batch,session,turn,detail) VALUES(?,?,?,?,?,?,?)',
               (now(), event, repo, batch, session, turn, detail))


def repository(path):
    result = subprocess.run(['git', '-C', str(path), 'rev-parse', '--show-toplevel'],
                            capture_output=True, text=True, encoding='utf-8', timeout=20)
    return os.path.normcase(os.path.realpath(result.stdout.strip())) if result.returncode == 0 else None


def discover(cwd):
    path = Path(cwd).resolve(strict=True)
    # A multi-repository workspace uses each immediate child Git checkout independently.
    children = [child for child in path.iterdir() if child.is_dir() and (child / '.git').exists()]
    roots = {repository(child) for child in children} if children else {repository(path)}
    return sorted(root for root in roots if root)


def read_only_command(command):
    """Recognize simple read commands only; arbitrary scripts cannot be proven read-only."""
    if not command or re.search(r'[\r\n;&|><`$(){}]', command):
        return False
    try:
        words = shlex.split(command, posix=False)
    except ValueError:
        return False
    if words[:2] in (['rtk', 'proxy'], ['cmd', '/c']):
        words = words[2:]
    if not words:
        return False
    name = Path(words[0]).stem.lower()
    if name == 'git':
        args = words[1:]
        if args[:1] == ['-C'] and len(args) > 2:
            args = args[2:]
        forbidden = ('--output', '--ext-diff', '--textconv', '--open-files-in-pager')
        return bool(args) and args[0] in ('status', 'log', 'diff', 'show', 'rev-parse', 'ls-files', 'ls-tree') \
            and not any(word.startswith(forbidden) for word in args)
    if name in ('rg', 'grep', 'findstr'):
        return not any(word.startswith(('--pre', '--hostname-bin')) for word in words[1:])
    return name in ('cat', 'type', 'get-content', 'get-childitem', 'get-item', 'ls', 'dir', 'pwd', 'get-location')


def write_repositories(payload):
    """Capture a baseline before known edits and conservatively before unknown shell commands."""
    tool = payload.get('tool_name', '')
    arguments = payload.get('tool_input') or {}
    if isinstance(arguments, str):
        arguments = {'command': arguments}
    command = arguments.get('command', arguments.get('cmd', ''))
    cwd = arguments.get('workdir') or payload['cwd']
    if tool in ('Bash', 'exec_command'):
        return [] if read_only_command(command) else discover(cwd)
    if tool in ('apply_patch', 'Edit', 'Write'):
        patch = command or arguments.get('input', arguments.get('patch', ''))
        paths = re.findall(r'^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$', patch, re.MULTILINE)
        paths += [arguments[key] for key in ('file_path', 'path') if isinstance(arguments.get(key), str)]
        if not paths:
            return discover(cwd)
        roots = set()
        for value in paths:
            target = Path(value.strip())
            if not target.is_absolute():
                target = Path(cwd) / target
            parent = target.parent
            while not parent.exists() and parent != parent.parent:
                parent = parent.parent
            root = repository(parent)
            if root:
                roots.add(root)
        return sorted(roots)
    return []


def snapshot(home, settings, action, repo, batch):
    directory = home / 'review-batches' / batch
    if action == 'Finish' and ((directory / 'review.json').exists() or (directory / 'no-changes.json').exists()):
        return
    command = [settings['powershell'], '-NoProfile', '-NonInteractive', '-File',
               str(home / 'Review-CodexBatch.ps1'), action, repo, batch]
    result = subprocess.run(command, capture_output=True, timeout=240,
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    # PowerShell scripts can return a success exit code after a terminating error, so verify the artifact.
    expected = directory / ('baseline.json' if action == 'Start' else 'review.json')
    if result.returncode != 0 or not expected.is_file():
        raise RuntimeError(f'{action} failed for {repo}. Batch {batch}; snapshot artifact missing or process failed.')


def finish_batch(db, home, settings, row):
    repo, batch = row['repo'], row['batch']
    db.execute("UPDATE batches SET phase='finishing', error=NULL WHERE repo=?", (repo,))
    try:
        snapshot(home, settings, 'Finish', repo, batch)
        folder = home / 'review-batches' / batch
        # Retain all participants with the batch, including those who left before the final turn.
        participants = [dict(item) for item in db.execute('SELECT * FROM members WHERE repo=?', (repo,))]
        (folder / 'hook-sessions.json').write_text(json.dumps(participants, indent=2), encoding='utf-8')
        manifest = folder / 'review.json'
        if manifest.exists() and not json.loads(manifest.read_text(encoding='utf-8-sig'))['Files']:
            manifest.replace(folder / 'no-changes.json')
        audit(db, 'finished', repo, batch, detail=str(len(participants)))
        db.execute('DELETE FROM members WHERE repo=?', (repo,))
        db.execute('DELETE FROM batches WHERE repo=?', (repo,))
    except Exception as error:
        db.execute("UPDATE batches SET phase='finish-failed', error=? WHERE repo=?", (str(error), repo))
        audit(db, 'finish-failed', repo, batch, detail=str(error))
        raise


def begin(db, home, settings, payload):
    session, turn = payload['session_id'], payload['turn_id']
    roots = write_repositories(payload)
    joined = []
    failures = []
    for repo in roots:
        db.execute('BEGIN IMMEDIATE')
        try:
            if db.execute('SELECT 1 FROM closed_turns WHERE session=? AND turn=?', (session, turn)).fetchone():
                db.commit()
                continue
            row = db.execute('SELECT * FROM batches WHERE repo=?', (repo,)).fetchone()
            if row and row['phase'] != 'recording':
                # A failed finalization must succeed before a new baseline can replace it.
                finish_batch(db, home, settings, row)
                row = None
            if not row:
                label = hashlib.sha256(repo.encode()).hexdigest()[:8]
                batch = f'hook-{label}-{time.strftime("%Y%m%d-%H%M%S")}-{uuid.uuid4().hex[:8]}'
                snapshot(home, settings, 'Start', repo, batch)
                db.execute('INSERT INTO batches(repo,batch,started) VALUES(?,?,?)', (repo, batch, now()))
                audit(db, 'started', repo, batch, session, turn)
            else:
                batch = row['batch']
            db.execute('INSERT OR IGNORE INTO members(repo,session,turn,entered) VALUES(?,?,?,?)',
                       (repo, session, turn, now()))
            audit(db, 'joined', repo, batch, session, turn)
            db.commit()
            joined.append({'repository': repo, 'batch': batch})
        except Exception as error:
            # Keep a failed finishing batch so a later call can retry rather than overwrite the baseline.
            db.commit()
            failures.append(str(error))
    return joined, failures


def end(db, home, settings, payload):
    session = payload['session_id']
    turn = payload.get('turn_id')
    failures = []
    db.execute('BEGIN IMMEDIATE')
    try:
        clause = 'session=? AND exited IS NULL' + (' AND turn=?' if turn else '')
        args = (session, turn) if turn else (session,)
        members = db.execute('SELECT * FROM members WHERE ' + clause, args).fetchall()
        for member in members:
            db.execute('INSERT OR IGNORE INTO closed_turns(session,turn) VALUES(?,?)', (session, member['turn']))
            db.execute('UPDATE members SET exited=?,reason=? WHERE repo=? AND session=? AND turn=?',
                       (now(), payload['hook_event_name'], member['repo'], session, member['turn']))
            row = db.execute('SELECT * FROM batches WHERE repo=?', (member['repo'],)).fetchone()
            remaining = db.execute('SELECT COUNT(*) FROM members WHERE repo=? AND exited IS NULL',
                                   (member['repo'],)).fetchone()[0]
            audit(db, 'left', member['repo'], row['batch'], session, member['turn'], str(remaining))
            if remaining == 0:
                try:
                    finish_batch(db, home, settings, row)
                except Exception as error:
                    failures.append(str(error))
        # Duplicate Stop can retry a prior failed Finish even after membership has been removed.
        failed = db.execute("SELECT * FROM batches WHERE phase='finish-failed'").fetchall()
        if not failures:
            for row in failed:
                try:
                    finish_batch(db, home, settings, row)
                except Exception as error:
                    failures.append(str(error))
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return failures


def validate(payload):
    event = payload.get('hook_event_name')
    if event not in ('UserPromptSubmit', 'PreToolUse', 'Stop', 'Interrupt', 'SessionEnd'):
        raise ValueError('Unsupported hook event')
    if not isinstance(payload.get('session_id'), str) or not payload['session_id']:
        raise ValueError('Missing session_id')
    if event != 'SessionEnd' and (not isinstance(payload.get('turn_id'), str) or not payload['turn_id']):
        raise ValueError('Missing turn_id')
    if event in ('UserPromptSubmit', 'PreToolUse') and not isinstance(payload.get('cwd'), str):
        raise ValueError('Missing cwd')
    # Subagents inherit their parent session. Their lifecycle must not close the parent's batch.
    return not payload.get('agent_id')


def drain(home, settings, db):
    queue = home / 'hook-end-queue'
    queue.mkdir(exist_ok=True)
    for path in sorted(queue.glob('*.json')):
        try:
            payload = json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            # Another worker may already have consumed this durable queue entry.
            continue
        errors = end(db, home, settings, payload)
        if errors:
            raise RuntimeError('; '.join(errors))
        path.unlink(missing_ok=True)


def status(db):
    return {'active': [dict(row) | {'sessions': [dict(member) for member in db.execute(
        'SELECT session,turn,entered FROM members WHERE repo=? AND exited IS NULL', (row['repo'],))]}
        for row in db.execute('SELECT * FROM batches')],
        'recent': [dict(row) for row in db.execute('SELECT * FROM history ORDER BY id DESC LIMIT 25')]}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--home', type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument('--status', action='store_true')
    parser.add_argument('--drain', action='store_true')
    args = parser.parse_args()
    home = args.home.resolve()
    if args.status:
        with connect(home) as db:
            print(json.dumps(status(db), ensure_ascii=True, indent=2))
        return
    settings = json.loads((home / 'hook-settings.json').read_text(encoding='utf-8-sig'))
    if args.drain:
        with connect(home) as db:
            drain(home, settings, db)
        return
    payload = json.load(sys.stdin)
    if not validate(payload):
        print('{}')
        return
    if payload['hook_event_name'] == 'UserPromptSubmit':
        # A message or research-only chat is not a writer and must not keep a batch open.
        print(json.dumps({'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit',
            'additionalContext': 'IDEA batch hooks are configured for lazy write detection. '
            'PreToolUse captures/joins the baseline before file edits or potentially mutating shell commands. '
            'Do not manually Start/Finish the same repository when its shared hook batch is active.'}}))
        return
    # Terminal hooks have a three-second limit. Persist the request and let an independent worker finish it.
    if payload['hook_event_name'] in ('Interrupt', 'SessionEnd'):
        queue = home / 'hook-end-queue'
        queue.mkdir(parents=True, exist_ok=True)
        minimal = {key: payload[key] for key in ('hook_event_name', 'session_id', 'turn_id') if key in payload}
        temporary = queue / (uuid.uuid4().hex + '.tmp')
        temporary.write_text(json.dumps(minimal), encoding='utf-8')
        temporary.replace(temporary.with_suffix('.json'))
        with (home / 'hook-worker.log').open('ab') as log:
            subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--home', str(home), '--drain'],
                             stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                             creationflags=(subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS) if os.name == 'nt' else 0,
                             start_new_session=os.name != 'nt')
        print('{}')
        return
    with connect(home) as db:
        drain(home, settings, db)
        if payload['hook_event_name'] == 'PreToolUse':
            joined, failures = begin(db, home, settings, payload)
            if failures:
                print(json.dumps({'systemMessage': 'Batch hook recording failed: ' + '; '.join(failures)}))
                return
            if joined:
                print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',
                    'additionalContext': 'Automatic IDEA batch hooks already captured/joined these repository baselines: '
                    + json.dumps(joined) + '. Do not run manual Start/Finish for these repositories. '
                    'Stop removes only this session/turn; the last participant finishes the shared snapshot. '
                    'Report if code edits extend outside these repositories.'}}))
                return
        else:
            failures = end(db, home, settings, payload)
            if failures:
                print(json.dumps({'systemMessage': 'Batch hook finalization failed: ' + '; '.join(failures)}))
                return
    print('{}')


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        # Hook errors remain visible without blocking a user's prompt or forcing a continuation.
        print(json.dumps({'systemMessage': 'Codex batch hook failed: ' + str(error)}))
        sys.exit(1)
