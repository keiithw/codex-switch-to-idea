"""Coordinate repository snapshots across overlapping Codex chat turns.

SQLite's transaction lock serializes membership changes and snapshot commands.
Only IDs, paths and lifecycle events are persisted, never prompt contents.
"""

import time
# Measure Python-side time from script entry, including the imports below.
SCRIPT_STARTED = time.perf_counter()

import argparse
from contextlib import closing, contextmanager
import hashlib
from datetime import datetime
import unicodedata
import json
import os
import re
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import uuid


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def new_batch_id(session):
    """Name a newly captured batch after its opening chat."""
    index = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex') / 'session_index.jsonl'
    label = session[:6]
    try:
        # The latest index entry reflects any title update before capture.
        for line in reversed(index.read_text(encoding='utf-8-sig').splitlines()):
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(entry, dict) and entry.get('id') == session:
                title = entry.get('thread_name')
                if isinstance(title, str) and title.strip():
                    label = ''.join(char if ord(char) <= 0xffff and unicodedata.category(char)[0] in 'LN'
                                    else '_' for char in title.strip()[:9])
                break
    except (OSError, UnicodeError):
        # Keep capturing even when Codex has not published a title yet.
        pass
    timestamp = datetime.now().strftime('%Y%m%d%H%M%S%f')[:15]
    return f'{label}-{uuid.uuid4().hex[:8]}-{timestamp}'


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
        CREATE TABLE IF NOT EXISTS finish_jobs (
            batch TEXT PRIMARY KEY, repo TEXT NOT NULL, participants TEXT NOT NULL,
            pinned INTEGER NOT NULL DEFAULT 0, error TEXT
        );
        CREATE INDEX IF NOT EXISTS finish_jobs_repo ON finish_jobs(repo, pinned);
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


def skip_batch_command(command, cwd=None):
    """Recognize simple reads and explicit branch switches; unknown scripts may write code."""
    if not command or re.search(r'[\r\n;&><`$(){}]', command):
        return False
    if '|' in command:
        # Only recognize literal PowerShell reads piped into a numeric output limit.
        # Other pipelines can execute expressions or write files.
        return bool(re.fullmatch(
            r'[ \t]*(?:Get-Content|Get-ChildItem|Get-Item)[ \t]+'
            r'(?:(?:-LiteralPath|-Path)[ \t]+)?'
            r"""(?:[\w./:\\-]+|"[\w ./:\\-]+"|'[\w ./:\\-]+')"""
            r'[ \t]*\|[ \t]*Select-Object[ \t]+-(?:First|Last)[ \t]+[0-9]+[ \t]*',
            command, re.IGNORECASE))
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
        git_cwd = cwd
        if args[:1] == ['-C'] and len(args) > 2:
            git_cwd = str(Path(cwd or os.curdir) / args[1].strip('"'))
            args = args[2:]
        forbidden = ('--output', '--ext-diff', '--textconv', '--open-files-in-pager')
        # A pure branch checkout establishes a new context; the first subsequent code write captures its baseline.
        branch_change = bool(args) and args[0] == 'switch'
        if args[:1] == ['checkout'] and len(args) == 2 and git_cwd and not args[1].startswith('-'):
            # checkout also restores files; exclude it only after verifying the argument is a local branch.
            branch_change = subprocess.run(['git', '-C', git_cwd, 'show-ref', '--verify', '--quiet',
                                             'refs/heads/' + args[1].strip('"')],
                                            capture_output=True, timeout=20).returncode == 0
        return bool(args) and (branch_change or args[0] in ('status', 'log', 'diff', 'show', 'rev-parse', 'ls-files', 'ls-tree')) \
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
        return [] if skip_batch_command(command, cwd) else discover(cwd)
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
    if action == 'Export' and ((directory / 'review.json').exists() or (directory / 'no-changes.json').exists()):
        return
    command = [settings['powershell'], '-NoProfile', '-NonInteractive', '-File',
               str(home / 'Review-CodexBatch.ps1'), action, repo, batch]
    result = subprocess.run(command, capture_output=True, timeout=240,
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    # PowerShell scripts can return a success exit code after a terminating error, so verify the artifact.
    expected = directory / {'Start': 'baseline.json', 'Pin': 'pending-finish.json', 'Export': 'review.json'}[action]
    if result.returncode != 0 or not expected.is_file():
        if (directory / 'branch-conflict.json').is_file():
            raise BranchScopeChanged('Batch branch identity changed: ' + batch)
        raise RuntimeError(f'{action} failed for {repo}. Batch {batch}; snapshot artifact missing or process failed.')


class BranchScopeChanged(RuntimeError):
    """Signals that the original branch boundary can no longer be verified."""


def scope_matches(home, row):
    folder = home / 'review-batches' / row['batch']
    if (folder / 'branch-conflict.json').exists():
        return False
    baseline = json.loads((folder / 'baseline.json').read_text(encoding='utf-8-sig'))
    if not baseline.get('Head') or not baseline.get('Branch'):
        return False
    branch = subprocess.check_output(['git', '-C', row['repo'], 'rev-parse', '--abbrev-ref', 'HEAD'], text=True).strip()
    if branch != baseline['Branch']:
        return False
    if branch == 'HEAD':
        head = subprocess.check_output(['git', '-C', row['repo'], 'rev-parse', 'HEAD'], text=True).strip()
        return head == baseline['Head']
    return subprocess.run(['git', '-C', row['repo'], 'merge-base', '--is-ancestor', baseline['Head'], 'HEAD'],
                          capture_output=True, timeout=20).returncode == 0


def invalidate_batch(db, home, row, clear_members=True):
    # Preserve evidence but remove the normal review entry point, preventing accidental code rollback.
    folder = home / 'review-batches' / row['batch']
    marker = folder / 'branch-conflict.json'
    if not marker.exists():
        marker.write_text(json.dumps({'Reason': 'Branch or HEAD identity changed, or legacy identity is unavailable.'}),
                          encoding='utf-8')
    manifest = folder / 'review.json'
    if manifest.exists():
        manifest.replace(folder / 'invalid-review.json')
    participants = [dict(item) for item in db.execute('SELECT * FROM members WHERE repo=?', (row['repo'],))]
    (folder / 'hook-sessions.json').write_text(json.dumps(participants, indent=2), encoding='utf-8')
    audit(db, 'scope-invalidated', row['repo'], row['batch'])
    if clear_members:
        db.execute('DELETE FROM members WHERE repo=?', (row['repo'],))
        db.execute('DELETE FROM batches WHERE repo=?', (row['repo'],))
    else:
        db.execute("UPDATE batches SET phase='scope-conflict' WHERE repo=?", (row['repo'],))


def queue_finish(db, row):
    """Move the batch and its participants to the durable queue in the same transaction."""
    repo, batch = row['repo'], row['batch']
    participants = [dict(item) for item in db.execute('SELECT * FROM members WHERE repo=?', (repo,))]
    db.execute('INSERT INTO finish_jobs(batch,repo,participants) VALUES(?,?,?)',
               (batch, repo, json.dumps(participants)))
    db.execute('DELETE FROM members WHERE repo=?', (repo,))
    db.execute('DELETE FROM batches WHERE repo=?', (repo,))


def force_finish_batch(home, settings, repo, batch):
    """Detach every participant and pin the selected pending batch under its repository lock."""
    with repository_finish_lock(home, repo):
        with connect(home) as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM batches WHERE repo=? AND batch=?', (repo, batch)).fetchone()
            if not row or row['phase'] != 'recording':
                raise RuntimeError('The selected batch is no longer pending.')
            queue_finish(db, row)
            # Pin before releasing the repository lock so later writes start after this batch.
            pin_finish_jobs(db, home, settings, repo)
            db.commit()
    launch_worker(home, '--drain')


@contextmanager
def finish_lock(path):
    """Serialize snapshot boundaries or exports without locking the session database."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=300)) as lock:
        lock.execute('BEGIN IMMEDIATE')
        yield


def repository_finish_lock(home, repo):
    """Share the end snapshot boundary between the worker and the next writer."""
    key = hashlib.sha256(repo.encode()).hexdigest()
    return finish_lock(home / 'hook-finish-locks' / (key + '.sqlite'))


class EndSnapshotPending(RuntimeError):
    """A retryable pin failure must not let a newer write enter the old snapshot."""


def pin_finish_jobs(db, home, settings, repo):
    """Freeze queued end trees while the caller holds the repository lock."""
    for job in db.execute('SELECT * FROM finish_jobs WHERE repo=? AND pinned=0 ORDER BY rowid', (repo,)).fetchall():
        batch = job['batch']
        folder = home / 'review-batches' / batch
        try:
            # A recovered legacy job may already have completed its immutable export.
            if not ((folder / 'review.json').is_file() or (folder / 'no-changes.json').is_file()):
                snapshot(home, settings, 'Pin', repo, batch)
        except BranchScopeChanged:
            atomic_preview_json(folder / 'hook-sessions.json', json.loads(job['participants']))
            audit(db, 'scope-invalidated', repo, batch)
            db.execute('DELETE FROM finish_jobs WHERE batch=?', (batch,))
        except Exception as error:
            db.execute('UPDATE finish_jobs SET error=? WHERE batch=?', (str(error), batch))
            audit(db, 'finish-failed', repo, batch, detail=str(error))
            raise EndSnapshotPending(f'Could not pin the previous IDEA review for {repo}: {error}') from error
        else:
            db.execute('UPDATE finish_jobs SET pinned=1, error=NULL WHERE batch=?', (batch,))


def drain_finish_jobs(home, settings, db):
    """Publish queued reviews from pinned trees without holding the session database write lock."""
    with finish_lock(home / 'hook-finish-worker.sqlite'):
        # Pin all available repositories before spending time exporting any one review.
        repos = db.execute('SELECT DISTINCT repo FROM finish_jobs WHERE pinned=0').fetchall()
        for row in repos:
            repo = row['repo']
            with repository_finish_lock(home, repo), db:
                try:
                    pin_finish_jobs(db, home, settings, repo)
                except EndSnapshotPending:
                    # Persist the failure so an unrelated repository can still finish.
                    pass
        for job in db.execute('SELECT * FROM finish_jobs WHERE pinned=1 ORDER BY rowid').fetchall():
            repo, batch = job['repo'], job['batch']
            folder = home / 'review-batches' / batch
            try:
                participants = json.loads(job['participants'])
                atomic_preview_json(folder / 'hook-sessions.json', participants)
                snapshot(home, settings, 'Export', repo, batch)
                manifest = folder / 'review.json'
                if manifest.exists() and not json.loads(manifest.read_text(encoding='utf-8-sig'))['Files']:
                    manifest.replace(folder / 'no-changes.json')
            except Exception as error:
                with db:
                    db.execute('UPDATE finish_jobs SET error=? WHERE batch=?', (str(error), batch))
                    audit(db, 'finish-failed', repo, batch, detail=str(error))
            else:
                with db:
                    audit(db, 'finished', repo, batch, detail=str(len(participants)))
                    db.execute('DELETE FROM finish_jobs WHERE batch=?', (batch,))


def begin(db, home, settings, payload):
    session, turn = payload['session_id'], payload['turn_id']
    roots = write_repositories(payload)
    joined = []
    failures = []
    for repo in roots:
        with repository_finish_lock(home, repo):
            try:
                # Drain only this repository's pending pins before holding the session write lock for Start.
                while True:
                    db.execute('BEGIN IMMEDIATE')
                    legacy = db.execute(
                        "SELECT * FROM batches WHERE repo=? AND phase IN ('finishing', 'finish-failed')",
                        (repo,)).fetchone()
                    if legacy:
                        queue_finish(db, legacy)
                    if not db.execute('SELECT 1 FROM finish_jobs WHERE repo=? AND pinned=0', (repo,)).fetchone():
                        break
                    db.commit()
                    pin_finish_jobs(db, home, settings, repo)
                    db.commit()
                if db.execute('SELECT 1 FROM closed_turns WHERE session=? AND turn=?', (session, turn)).fetchone():
                    db.commit()
                    continue
                row = db.execute('SELECT * FROM batches WHERE repo=?', (repo,)).fetchone()
                carried = []
                previous = None
                if row and (row['phase'] == 'scope-conflict' or not scope_matches(home, row)):
                    # Carry still-active participants into a fresh baseline on the current branch.
                    carried = db.execute('SELECT * FROM members WHERE repo=? AND exited IS NULL', (repo,)).fetchall()
                    previous = row
                    invalidate_batch(db, home, row, clear_members=False)
                    row = None
                if not row:
                    batch = new_batch_id(session)
                    snapshot(home, settings, 'Start', repo, batch)
                    if previous:
                        db.execute('DELETE FROM batches WHERE repo=?', (repo,))
                        db.execute('DELETE FROM members WHERE repo=?', (repo,))
                        for member in carried:
                            db.execute('INSERT INTO members(repo,session,turn,entered) VALUES(?,?,?,?)',
                                       (repo, member['session'], member['turn'], now()))
                    db.execute('INSERT INTO batches(repo,batch,started) VALUES(?,?,?)', (repo, batch, now()))
                    audit(db, 'started', repo, batch, session, turn)
                else:
                    batch = row['batch']
                inserted = db.execute('INSERT OR IGNORE INTO members(repo,session,turn,entered) VALUES(?,?,?,?)',
                                      (repo, session, turn, now())).rowcount
                if inserted or previous:
                    audit(db, 'joined', repo, batch, session, turn)
                db.commit()
                if inserted or previous:
                    joined.append({'repository': repo, 'batch': batch})
            except EndSnapshotPending:
                db.commit()
                raise
            except Exception as error:
                # Preserve detached jobs and any pin failure for a later retry.
                db.commit()
                failures.append(str(error))
    return joined, failures


def end(db, payload):
    """Detach the last participant's batch and durably enqueue its review."""
    session = payload['session_id']
    turn = payload.get('turn_id')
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
                queue_finish(db, row)
        # Recover synchronous failures from the installed version on the next close event.
        for row in db.execute("SELECT * FROM batches WHERE phase IN ('finishing', 'finish-failed')").fetchall():
            queue_finish(db, row)
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return bool(db.execute('SELECT 1 FROM finish_jobs LIMIT 1').fetchone())


def preview_git(repo, *args):
    """Read Git's machine-readable output without refreshing or locking the index."""
    return subprocess.run(['git', '--no-optional-locks', '-C', str(repo), *args],
                          capture_output=True, timeout=15, check=False,
                          creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)


def shell_preview_paths(repo):
    """Find tracked and unignored untracked paths that differ from the checkout baseline."""
    paths = set()
    for args in (('ls-files', '-z', '-m', '-d', '-o', '--exclude-standard'),
                 ('diff', '--cached', '--name-only', '-z', '--no-renames', '--')):
        result = preview_git(repo, *args)
        result.check_returncode()
        paths.update(os.fsdecode(name) for name in result.stdout.split(b'\0') if name)
    return paths


def committed_preview_text(repo, revision, relative):
    """Read the pre-tool committed text for a path that was clean before the command."""
    if not revision:
        return [True, '', False]
    ref = revision + ':' + relative
    size = preview_git(repo, 'cat-file', '-s', ref)
    if size.returncode:
        return [True, '', False]
    if int(size.stdout) > 512 * 1024:
        return [False, '', False]
    blob = preview_git(repo, 'cat-file', 'blob', ref)
    try:
        text = blob.stdout.decode('utf-8')
    except UnicodeError:
        return [False, '', False]
    return [not blob.returncode and chr(0) not in text, text.replace('\r\n', '\n').replace('\r', '\n'), True]


def tool_preview(home, db, payload, before):
    """Pair per-tool text reads and notify IDEA of actual changes in the active batch."""
    tool = payload.get('tool_name')
    shell = tool in ('Bash', 'exec_command')
    if not shell and tool not in ('apply_patch', 'Edit', 'Write'):
        return
    args = payload.get('tool_input') or {}
    args = {'command': args} if isinstance(args, str) else args
    patch = next((args[key] for key in ('command', 'input', 'patch', 'cmd')
                  if isinstance(args.get(key), str) and args[key]), '')
    paths = re.findall(r'^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$', patch, re.MULTILINE)
    tool_id = payload.get('tool_use_id')
    if not isinstance(tool_id, str) or not tool_id or (not shell and not paths):
        return
    session, turn = payload['session_id'], payload['turn_id']
    key = hashlib.sha256(json.dumps([session, turn, tool_id]).encode()).hexdigest()
    cwd = Path(args.get('workdir') or payload['cwd'])
    # Use the same shell filter as baseline capture to avoid scanning repositories for read-only commands.
    shell_roots = set(write_repositories(payload)) if shell and before else set()
    queued = False
    # Reuse the active membership to keep previews within the baseline's repository.
    for row in db.execute("""SELECT b.repo,b.batch FROM batches b JOIN members m ON b.repo=m.repo
                            WHERE b.phase='recording' AND m.session=? AND m.turn=? AND m.exited IS NULL""",
                          (session, turn)).fetchall():
        repo = Path(row['repo']).resolve()
        folder = home / 'review-batches' / row['batch']
        pending = folder / ('patch-' + key + '.json')
        if before:
            if shell and row['repo'] not in shell_roots:
                continue
            files = {}
            revision = None
            if shell:
                head = preview_git(repo, 'rev-parse', '--verify', 'HEAD')
                revision = head.stdout.decode('ascii').strip() if not head.returncode else None
            for value in sorted(shell_preview_paths(repo)) if shell else paths:
                target = ((repo if shell else cwd) / value.strip()).resolve()
                if not target.is_relative_to(repo):
                    continue
                relative = target.relative_to(repo)
                if '.git' not in relative.parts:
                    files[relative.as_posix()] = preview_text(target)
            if shell or files:
                atomic_preview_json(pending, {'files': files, 'revision': revision})
            continue
        # Ignore unmatched post events and partial writes that did not change the saved text.
        try:
            before_state = json.loads(pending.read_text(encoding='utf-8'))
        except FileNotFoundError:
            continue
        files = before_state['files']
        candidates = sorted(set(files) | shell_preview_paths(repo)) if shell else files
        captured = {}
        for relative in candidates:
            target = (repo / relative).resolve()
            if not target.is_relative_to(repo) or '.git' in target.relative_to(repo).parts:
                continue
            captured[relative] = preview_text(target)
        if captured:
            # Freeze the working tree before returning control to the next tool call.
            queue = home / 'hook-preview-queue'
            queue.mkdir(exist_ok=True)
            job = {'batch': row['batch'], 'repository': str(repo), 'before': before_state, 'after': captured}
            atomic_preview_json(queue / f'{time.time_ns():020d}-{uuid.uuid4().hex}.json', job)
            queued = True
        pending.unlink(missing_ok=True)
    return queued


def drain_previews(home):
    """Serialize background publishers without taking the snapshot database lock."""
    with sqlite3.connect(home / 'hook-preview-worker.sqlite', timeout=300) as lock:
        lock.execute('BEGIN IMMEDIATE')
        queue = home / 'hook-preview-queue'
        for path in sorted(queue.glob('*.json')):
            job = json.loads(path.read_text(encoding='utf-8'))
            repo = Path(job['repository'])
            state = job['before']
            changes = []
            # Compare the captured text only. Clean files use the immutable pre-tool Git revision.
            for relative, current in job['after'].items():
                previous = state['files'].get(relative)
                if previous is None:
                    previous = committed_preview_text(repo, state['revision'], relative)
                if previous != current and previous[0] and current[0]:
                    changes.append({'path': relative, 'before': previous[1], 'after': current[1],
                                    'hadBefore': previous[2], 'hasAfter': current[2]})
            if changes:
                notices = home / 'live-review'
                notices.mkdir(exist_ok=True)
                atomic_preview_json(notices / (job['batch'] + '.json'),
                                    {'batch': job['batch'], 'repository': str(repo), 'files': changes})
            path.unlink()


def launch_worker(home, action):
    """Detach workers so Codex can continue after the durable request is written."""
    with (home / 'hook-worker.log').open('ab') as log:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--home', str(home), action],
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         creationflags=(subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS) if os.name == 'nt' else 0,
                         start_new_session=os.name != 'nt')


def preview_text(path):
    """Return text and existence for small UTF-8 files, skipping unsupported paths."""
    try:
        if not path.exists():
            return [True, '', False]
        if path.is_file() and path.stat().st_size <= 512 * 1024:
            with path.open(encoding='utf-8') as stream:
                text = stream.read(512 * 1024 + 1)
            if len(text) <= 512 * 1024 and chr(0) not in text:
                return [True, text, True]
    except (OSError, UnicodeError):
        pass
    return [False, '', False]


def atomic_preview_json(path, value):
    """Make complete notices visible to IDEA in a single rename."""
    temporary = path.with_name(uuid.uuid4().hex + '.tmp')
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def diagnostics_capture(root):
    """Read the latest local capture, if one has been started."""
    try:
        capture = json.loads((root / 'capture.json').read_text(encoding='utf-8'))
        if (not isinstance(capture, dict)
                or not re.fullmatch(r'[0-9a-f]{32}', str(capture.get('id')))
                or not isinstance(capture.get('until'), (int, float))):
            raise ValueError('Invalid hook diagnostics capture')
        return capture
    except FileNotFoundError:
        return None


def diagnostics_control(root, action):
    """Start, report on, or stop a 15-minute capture without altering hook settings."""
    capture = diagnostics_capture(root)
    if action == 'start':
        if capture and time.time() < capture['until']:
            print('Diagnostics already active. Use --diagnostics report or stop.')
            return
        capture = {'id': uuid.uuid4().hex, 'until': time.time() + 15 * 60}
        (root / capture['id']).mkdir(parents=True)
        atomic_preview_json(root / 'capture.json', capture)
        print('Diagnostics started for 15 minutes. Run your task, then use --diagnostics stop.')
        return
    if not capture:
        print('No capture yet. Use --diagnostics start.')
        return
    # Freeze the capture window while allowing hooks already in flight to finish writing their samples.
    if action == 'stop' and time.time() < capture['until']:
        capture['until'] = time.time()
        atomic_preview_json(root / 'capture.json', capture)
    samples = {}
    for path in (root / capture['id']).glob('*.json'):
        row = json.loads(path.read_text(encoding='utf-8'))
        key = (row['process'], row['event'], row['tool'], row['route'])
        samples.setdefault(key, []).append(row)
    print('Capture active.' if time.time() < capture['until'] else 'Capture closed.')
    print(f"{'Process':<12} {'Event':<17} {'Tool':<14} {'Route':<10} {'Count':>6} "
          f"{'Python total':>13} {'Python max':>11} {'Shell count':>11} {'Shell total':>11} {'Shell max':>10}")
    for (process, event, tool, route), rows in sorted(samples.items()):
        times = [row['ms'] for row in rows]
        shell = [row['shell_ms'] for row in rows if 'shell_ms' in row]
        shell_total = f'{sum(shell):.2f}' if shell else '-'
        shell_max = f'{max(shell):.2f}' if shell else '-'
        print(f'{process:<12} {event:<17} {tool:<14} {route:<10} {len(times):>6} '
              f'{sum(times):>13.2f} {max(times):>11.2f} {len(shell):>11} {shell_total:>11} {shell_max:>10}')
    print('Durations are in milliseconds. Shell time includes Python time.')
    if not samples:
        print('No completed hooks or workers recorded yet.')


def powershell_elapsed_ms(finished_ns):
    """Measure a Windows PowerShell parent from process creation to hook completion."""
    if os.name != 'nt':
        return None

    # The wrapper stays alive while Python runs. Read only its image name and creation time.
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.QueryFullProcessImageNameW.argtypes = (
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
    process = kernel.OpenProcess(0x1000, False, os.getppid())  # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        return None
    try:
        image = ctypes.create_unicode_buffer(32768)
        capacity = wintypes.DWORD(len(image))
        if not kernel.QueryFullProcessImageNameW(process, 0, image, ctypes.byref(capacity)):
            return None
        if Path(image.value).name.lower() not in ('powershell.exe', 'pwsh.exe'):
            return None
        created, exited, kernel_time, user_time = (wintypes.FILETIME() for _ in range(4))
        if not kernel.GetProcessTimes(process, ctypes.byref(created), ctypes.byref(exited),
                                      ctypes.byref(kernel_time), ctypes.byref(user_time)):
            return None
        # Windows FILETIME counts 100 ns intervals from 1601. Convert to Unix nanoseconds.
        started_ns = ((created.dwHighDateTime << 32) | created.dwLowDateTime) * 100 - 11_644_473_600_000_000_000
        elapsed = (finished_ns - started_ns) / 1_000_000
        return round(elapsed, 3) if elapsed >= 0 else None
    finally:
        kernel.CloseHandle(process)


def run_with_diagnostics(home, args):
    """Measure the foreground hook and detached worker processes independently."""
    root = home / 'hook-diagnostics'
    try:
        capture = diagnostics_capture(root)
    except (OSError, ValueError):
        # Diagnostic storage must never prevent the hook from handling the event.
        capture = None
    if not capture or time.time() >= capture['until']:
        run_hook(home, args, None)
        return

    # Keep only fixed labels and durations. Never copy payload values such as commands or paths.
    if args.drain or args.drain_previews:
        event = 'Preview worker' if args.drain_previews else 'Finish worker'
        sample = dict(process='background', event=event, tool='-', route='-')
    else:
        sample = dict(process='foreground', event='Unknown', tool='-', route='hook')
    try:
        run_hook(home, args, sample)
    finally:
        sample['ms'] = round((time.perf_counter() - SCRIPT_STARTED) * 1000, 3)
        if sample['process'] == 'foreground':
            try:
                shell_ms = powershell_elapsed_ms(time.time_ns())
                if shell_ms is not None:
                    sample['shell_ms'] = shell_ms
            except OSError:
                # Keep the Python timing when the parent cannot be inspected.
                pass
        try:
            atomic_preview_json(root / capture['id'] / (uuid.uuid4().hex + '.json'), sample)
        except OSError:
            # Failed diagnostic writes must preserve the hook's result and stdout.
            pass


def validate(payload):
    event = payload.get('hook_event_name')
    if event not in ('UserPromptSubmit', 'PreToolUse', 'PostToolUse', 'Stop', 'Interrupt', 'SessionEnd'):
        raise ValueError('Unsupported hook event')
    if not isinstance(payload.get('session_id'), str) or not payload['session_id']:
        raise ValueError('Missing session_id')
    if event != 'SessionEnd' and (not isinstance(payload.get('turn_id'), str) or not payload['turn_id']):
        raise ValueError('Missing turn_id')
    if event in ('UserPromptSubmit', 'PreToolUse', 'PostToolUse') and not isinstance(payload.get('cwd'), str):
        raise ValueError('Missing cwd')
    # Subagents inherit their parent session. Their lifecycle must not close the parent's batch.
    return not payload.get('agent_id')


def drain_end_requests(home, db):
    queue = home / 'hook-end-queue'
    queue.mkdir(exist_ok=True)
    for path in sorted(queue.glob('*.json')):
        try:
            payload = json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            # Another worker may already have consumed this durable queue entry.
            continue
        end(db, payload)
        path.unlink(missing_ok=True)


def status(db):
    return {'active': [dict(row) | {'sessions': [dict(member) for member in db.execute(
        'SELECT session,turn,entered FROM members WHERE repo=? AND exited IS NULL', (row['repo'],))]}
        for row in db.execute('SELECT * FROM batches')],
        'pending': [dict(row) for row in db.execute('SELECT batch,repo,pinned,error FROM finish_jobs ORDER BY rowid')],
        'recent': [dict(row) for row in db.execute('SELECT * FROM history ORDER BY id DESC LIMIT 25')]}


def main():
    sys.stdin.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser()
    parser.add_argument('--home', type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument('--status', action='store_true')
    parser.add_argument('--diagnostics', choices=('start', 'report', 'stop'),
                        help='Measure local hook durations in a temporary capture window.')
    parser.add_argument('--drain', action='store_true')
    parser.add_argument('--drain-previews', action='store_true')
    parser.add_argument('--force-finish', nargs=2, metavar=('REPOSITORY', 'BATCH'))
    args = parser.parse_args()
    home = args.home.resolve()
    if args.force_finish:
        settings = json.loads((home / 'hook-settings.json').read_text(encoding='utf-8-sig'))
        force_finish_batch(home, settings, args.force_finish[0], args.force_finish[1])
        return
    if args.status:
        with connect(home) as db:
            print(json.dumps(status(db), ensure_ascii=True, indent=2))
        return
    if args.diagnostics:
        diagnostics_control(home / 'hook-diagnostics', args.diagnostics)
        return
    run_with_diagnostics(home, args)


def run_hook(home, args, sample):
    """Run the configured hook or worker, with optional timing labels."""
    if args.drain_previews:
        drain_previews(home)
        return
    if args.drain:
        settings = json.loads((home / 'hook-settings.json').read_text(encoding='utf-8-sig'))
        with connect(home) as db:
            drain_end_requests(home, db)
            drain_finish_jobs(home, settings, db)
        return
    payload = json.load(sys.stdin)
    if not validate(payload):
        print('{}')
        return
    if sample is not None:
        # The event is validated above. Limit the tool label to the registered matchers.
        sample['event'] = payload['hook_event_name']
        tool = payload.get('tool_name')
        if tool in ('Bash', 'exec_command', 'apply_patch', 'Edit', 'Write'):
            sample['tool'] = tool
    if payload['hook_event_name'] == 'UserPromptSubmit':
        # A message or research-only chat is not a writer and must not keep a batch open.
        print(json.dumps({'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit',
            'additionalContext': 'IDEA batch hooks are configured for lazy write detection. '
            'PreToolUse captures/joins the baseline before file edits or potentially mutating shell commands. '
            'Do not manually Start/Finish the same repository when its shared hook batch is active.'}}))
        return
    # Bypass settings, SQLite and repository discovery on both sides of a recognized read.
    if payload['hook_event_name'] in ('PreToolUse', 'PostToolUse') and payload.get('tool_name') in ('Bash', 'exec_command'):
        arguments = payload.get('tool_input') or {}
        if isinstance(arguments, str):
            arguments = {'command': arguments}
        command = arguments.get('command', arguments.get('cmd', ''))
        if skip_batch_command(command, arguments.get('workdir') or payload['cwd']):
            if sample is not None:
                sample['route'] = 'read-only'
            print('{}')
            return
    settings = json.loads((home / 'hook-settings.json').read_text(encoding='utf-8-sig'))
    # Terminal hooks have a three-second limit. Persist the request and let an independent worker finish it.
    if payload['hook_event_name'] in ('Interrupt', 'SessionEnd'):
        queue = home / 'hook-end-queue'
        queue.mkdir(parents=True, exist_ok=True)
        minimal = {key: payload[key] for key in ('hook_event_name', 'session_id', 'turn_id') if key in payload}
        temporary = queue / (uuid.uuid4().hex + '.tmp')
        temporary.write_text(json.dumps(minimal), encoding='utf-8')
        temporary.replace(temporary.with_suffix('.json'))
        launch_worker(home, '--drain')
        print('{}')
        return
    with connect(home) as db:
        if payload['hook_event_name'] == 'PostToolUse':
            if tool_preview(home, db, payload, before=False):
                launch_worker(home, '--drain-previews')
            print('{}')
            return
        drain_end_requests(home, db)
        if payload['hook_event_name'] == 'PreToolUse':
            try:
                joined, failures = begin(db, home, settings, payload)
            except EndSnapshotPending as error:
                print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',
                    'permissionDecision': 'deny', 'permissionDecisionReason': str(error)}}))
                return
            if db.execute('SELECT 1 FROM finish_jobs LIMIT 1').fetchone():
                launch_worker(home, '--drain')
            if failures:
                print(json.dumps({'systemMessage': 'Batch hook recording failed: ' + '; '.join(failures)}))
                return
            tool_preview(home, db, payload, before=True)
            if joined:
                print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',
                    'additionalContext': 'Automatic IDEA batch hooks already captured/joined these repository baselines: '
                    + json.dumps(joined) + '. Do not run manual Start/Finish for these repositories. '
                    'Stop removes only this session/turn; the last participant queues the shared review. '
                    'Report if code edits extend outside these repositories.'}}))
                return
        else:
            if end(db, payload):
                launch_worker(home, '--drain')
    print('{}')


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        # Hook errors remain visible without blocking a user's prompt or forcing a continuation.
        print(json.dumps({'systemMessage': 'Codex batch hook failed: ' + str(error)}))
        sys.exit(1)
