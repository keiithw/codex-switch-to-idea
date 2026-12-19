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
        CREATE TABLE IF NOT EXISTS session_repositories (
            session TEXT PRIMARY KEY, repositories TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS finish_jobs (
            batch TEXT PRIMARY KEY, repo TEXT NOT NULL, participants TEXT NOT NULL,
            pinned INTEGER NOT NULL DEFAULT 0, error TEXT
        );
        CREATE INDEX IF NOT EXISTS finish_jobs_repo ON finish_jobs(repo, pinned);
        CREATE TABLE IF NOT EXISTS turn_batches (
            batch TEXT PRIMARY KEY, repo TEXT NOT NULL, session TEXT NOT NULL,
            turn TEXT NOT NULL, started TEXT NOT NULL, UNIQUE(repo, session, turn)
        );
        CREATE TABLE IF NOT EXISTS turn_tools (
            batch TEXT NOT NULL, tool TEXT NOT NULL, repo TEXT NOT NULL,
            shell INTEGER NOT NULL, before_state TEXT NOT NULL, overlaps TEXT NOT NULL DEFAULT '[]',
            PRIMARY KEY(batch, tool)
        );
        CREATE INDEX IF NOT EXISTS turn_tools_repo ON turn_tools(repo);
        CREATE TABLE IF NOT EXISTS write_reservations (
            repo TEXT NOT NULL, session TEXT NOT NULL, turn TEXT NOT NULL, tool TEXT NOT NULL,
            paths TEXT NOT NULL, started REAL NOT NULL, PRIMARY KEY(repo, session, turn, tool)
        );
        CREATE TABLE IF NOT EXISTS turn_files (
            batch TEXT NOT NULL, path TEXT NOT NULL, before_text TEXT,
            after_text TEXT, conflict INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(batch, path)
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


def excluded_review_path(path):
    """Keep Codex runtime files and repositories outside the review scope."""
    resolved = Path(path).resolve()
    codex_home = Path(os.environ.get('CODEX_HOME') or (Path.home() / '.codex')).resolve()
    return resolved.is_relative_to(codex_home) or any(part.casefold() == '.codex' for part in resolved.parts)


def review_repository(path):
    """Resolve one repository without scanning child checkouts."""
    if excluded_review_path(path):
        return None
    root = repository(path)
    return root if root and not excluded_review_path(root) else None


def edit_paths(arguments):
    """Read the explicit source and destination paths supplied by edit tools."""
    patch = next((arguments[key] for key in ('command', 'input', 'patch', 'cmd')
                  if isinstance(arguments.get(key), str) and arguments[key]), '')
    paths = re.findall(r'^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$', patch, re.MULTILINE)
    return paths + [arguments[key] for key in ('file_path', 'path') if isinstance(arguments.get(key), str)]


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


def write_repositories(payload, db):
    """Use edit targets or the repository scope chosen for a Shell invocation."""
    tool = payload.get('tool_name', '')
    arguments = payload.get('tool_input') or {}
    if isinstance(arguments, str):
        arguments = {'command': arguments}
    command = arguments.get('command', arguments.get('cmd', ''))
    cwd = arguments.get('workdir') or payload['cwd']
    if tool in ('apply_patch', 'Edit', 'Write'):
        paths = edit_paths(arguments)
    else:
        paths = []
    if paths:
        # Group by existing parent so files in one directory share a Git query.
        parents = set()
        for value in paths:
            target = Path(value.strip())
            if not target.is_absolute():
                target = Path(cwd) / target
            if excluded_review_path(target):
                continue
            parent = target.parent
            while not parent.exists() and parent != parent.parent:
                parent = parent.parent
            parents.add(parent.resolve())
        # Let Git resolve each distinct directory, including nested repos and linked worktrees.
        roots = {root for parent in parents if (root := review_repository(parent))}
        return sorted(roots)
    if tool not in ('Bash', 'exec_command', 'apply_patch', 'Edit', 'Write'):
        return []
    if excluded_review_path(cwd) or (tool in ('Bash', 'exec_command') and skip_batch_command(command, cwd)):
        return []
    # An explicit chat selection supports scripts that write across several repositories.
    selected = db.execute('SELECT repositories FROM session_repositories WHERE session=?',
                          (payload['session_id'],)).fetchone()
    if selected:
        return [root for root in json.loads(selected['repositories']) if not excluded_review_path(root)]
    root = review_repository(cwd)
    return [root] if root else []


def reserve_tool(db, payload, wait_seconds=8, *, roots=None):
    """Give overlapping writers a bounded opportunity to complete capture in order."""
    tool = payload.get('tool_use_id')
    if not tool:
        return True
    session, turn = payload['session_id'], payload['turn_id']
    if roots is None:
        roots = write_repositories(payload, db)
    if not roots:
        return True
    arguments = payload.get('tool_input') or {}
    arguments = {'command': arguments} if isinstance(arguments, str) else arguments
    cwd = Path(arguments.get('workdir') or payload['cwd'])
    declared = edit_paths(arguments) if payload['tool_name'] in ('apply_patch', 'Edit', 'Write') else []
    targets = {os.path.normcase(os.path.realpath(cwd / name.strip())) for name in declared}
    deadline = time.monotonic() + wait_seconds
    while True:
        # Reserve all involved worktrees together so different repo orders cannot deadlock.
        with db:
            db.execute('BEGIN IMMEDIATE')
            clock = time.time()
            db.execute('DELETE FROM write_reservations WHERE started<?', (clock - 600,))
            blocked = []
            for root in roots:
                peers = db.execute('''SELECT paths FROM write_reservations
                                      WHERE repo=? AND NOT (session=? AND turn=?)''', (root, session, turn))
                for row in peers:
                    paths = json.loads(row['paths'])
                    if not targets or not paths or not targets.isdisjoint(paths):
                        blocked.append(root)
                        break
            if not blocked or time.monotonic() >= deadline:
                # Interdependent or long commands can continue with conservative conflict capture.
                db.executemany('INSERT OR REPLACE INTO write_reservations VALUES(?,?,?,?,?,?)',
                               ((root, session, turn, tool, json.dumps(sorted(targets)), clock) for root in roots))
                for root in blocked:
                    audit(db, 'write-reservation-timeout', root, session=session, turn=turn, detail=tool)
                return not blocked
        time.sleep(min(0.15, max(0, deadline - time.monotonic())))


def release_tool(db, payload):
    """Allow the next writer after the current tool's snapshot has been captured."""
    with db:
        db.execute('DELETE FROM write_reservations WHERE session=? AND turn=? AND tool=?',
                   (payload['session_id'], payload['turn_id'], payload.get('tool_use_id')))


def snapshot(home, settings, action, repo, batch):
    directory = home / 'review-batches' / batch
    if action == 'Export' and ((directory / 'review.json').is_file() or (directory / 'no-changes.json').is_file()):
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
        with closing(connect(home)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            turn_row = db.execute('SELECT * FROM turn_batches WHERE repo=? AND batch=?', (repo, batch)).fetchone()
            if turn_row:
                queue_turn_finish(db, turn_row, 'ForceFinish')
                db.commit()
                launch_worker(home, '--drain')
                return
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


def drain_finish_jobs(home, settings, db, retry=None):
    """Publish queued reviews or retry one pinned batch under the same worker lock."""
    with finish_lock(home / 'hook-finish-worker.sqlite'):
        if retry is None:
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
            jobs = db.execute('SELECT * FROM finish_jobs WHERE pinned=1 ORDER BY rowid').fetchall()
        else:
            # Recheck eligibility after acquiring the worker lock. An automatic retry may already have completed.
            repo, batch = retry
            folder = home / 'review-batches' / batch
            job = db.execute('SELECT * FROM finish_jobs WHERE repo=? AND batch=?', retry).fetchone()
            if not job and any((folder / name).is_file() for name in ('review.json', 'no-changes.json')):
                baseline = json.loads((folder / 'baseline.json').read_text(encoding='utf-8-sig'))
                if os.path.normcase(os.path.realpath(baseline['Repository'])) == repo:
                    return
            if not job or not job['pinned'] or not job['error']:
                raise RuntimeError('The selected batch has no failed export with a saved snapshot.')
            jobs = [job]
        for job in jobs:
            repo, batch = job['repo'], job['batch']
            folder = home / 'review-batches' / batch
            try:
                participants = json.loads(job['participants'])
                atomic_preview_json(folder / 'hook-sessions.json', participants)
                baseline = json.loads((folder / 'baseline.json').read_text(encoding='utf-8-sig'))
                if baseline.get('Mode') == 'turn':
                    export_turn(db, folder, batch, baseline)
                else:
                    snapshot(home, settings, 'Export', repo, batch)
                manifest = folder / 'review.json'
                if manifest.is_file() and not any(json.loads(manifest.read_text(encoding='utf-8-sig')).get(key)
                                                 for key in ('Files', 'Conflicts')):
                    manifest.replace(folder / 'no-changes.json')
            except Exception as error:
                with db:
                    db.execute('UPDATE finish_jobs SET error=? WHERE batch=?', (str(error), batch))
                    audit(db, 'finish-failed', repo, batch, detail=str(error))
                # The explicit retry returns the latest failure to IDEA while keeping the queued snapshot.
                if retry is not None:
                    raise RuntimeError(f'Export failed: {error}') from error
            else:
                with db:
                    audit(db, 'finished', repo, batch, detail=str(len(participants)))
                    db.execute('DELETE FROM finish_jobs WHERE batch=?', (batch,))
                    db.execute('DELETE FROM turn_files WHERE batch=?', (batch,))


def queue_turn_finish(db, row, reason):
    """Queue a turn's captured data, marking any interrupted tool window as uncertain."""
    batch = row['batch']
    for window in db.execute('SELECT * FROM turn_tools WHERE batch=?', (batch,)).fetchall():
        if window['shell']:
            # Shell candidates include pre-existing dirty files. An unpaired window
            # cannot attribute those paths or invalidate changes captured by paired tools.
            mark_turn_conflict(db, batch, '(unfinished shell write)')
            audit(db, 'unpaired-shell', row['repo'], batch, row['session'], row['turn'], window['tool'])
            continue
        state = json.loads(window['before_state'])
        for relative in state['files']:
            mark_turn_conflict(db, batch, relative)
    participant = dict(row) | {'exited': now(), 'reason': reason}
    db.execute('INSERT INTO finish_jobs(batch,repo,participants,pinned) VALUES(?,?,?,1)',
               (batch, row['repo'], json.dumps([participant])))
    db.execute('DELETE FROM turn_tools WHERE batch=?', (batch,))
    db.execute('DELETE FROM turn_batches WHERE batch=?', (batch,))
    if reason != 'BranchChanged':
        db.execute('INSERT OR IGNORE INTO closed_turns VALUES(?,?)', (row['session'], row['turn']))
    audit(db, 'queued-turn', row['repo'], batch, row['session'], row['turn'], reason)


def begin(db, home, settings, payload, *, roots=None):
    """Assign each intended repository to the current turn and record the tool's pre-write state."""
    session, turn = payload['session_id'], payload['turn_id']
    if roots is None:
        roots = write_repositories(payload, db)
    joined = []
    for repo in roots:
        with repository_finish_lock(home, repo):
            # Freeze older shared batches before the first new write can enter their worktree.
            with db:
                db.execute('BEGIN IMMEDIATE')
                legacy = db.execute('SELECT * FROM batches WHERE repo=?', (repo,)).fetchone()
                if legacy:
                    queue_finish(db, legacy)
            try:
                with db:
                    pin_finish_jobs(db, home, settings, repo)
            except EndSnapshotPending:
                raise
            # Sample the repository without blocking session metadata writes in other worktrees.
            state = capture_tool_before(repo, payload)
            with db:
                db.execute('BEGIN IMMEDIATE')
                if db.execute('SELECT 1 FROM closed_turns WHERE session=? AND turn=?', (session, turn)).fetchone():
                    continue
                row = db.execute('SELECT * FROM turn_batches WHERE repo=? AND session=? AND turn=?',
                                 (repo, session, turn)).fetchone()
                if row and not scope_matches(home, row):
                    queue_turn_finish(db, row, 'BranchChanged')
                    row = None
                if row:
                    batch = row['batch']
                else:
                    batch = new_batch_id(session)
                    folder = home / 'review-batches' / batch
                    folder.mkdir(parents=True)
                    atomic_preview_json(folder / 'baseline.json', {
                        'Repository': str(Path(repo).resolve()), 'Branch': state['branch'],
                        'Head': state['revision'], 'Mode': 'turn',
                    })
                    db.execute('INSERT INTO turn_batches VALUES(?,?,?,?,?)', (batch, repo, session, turn, now()))
                    audit(db, 'started-turn', repo, batch, session, turn)
                    joined.append({'repository': repo, 'batch': batch})
                register_tool(db, repo, batch, payload, state)
    return joined, []


def end(db, payload):
    """Detach the last participant's batch and durably enqueue its review."""
    session = payload['session_id']
    turn = payload.get('turn_id')
    db.execute('BEGIN IMMEDIATE')
    try:
        clause = 'session=? AND exited IS NULL' + (' AND turn=?' if turn else '')
        args = (session, turn) if turn else (session,)
        # End only matching turn batches. Older shared memberships keep their original lifecycle.
        scope = 'session=?' + (' AND turn=?' if turn else '')
        for row in db.execute('SELECT * FROM turn_batches WHERE ' + scope, args).fetchall():
            queue_turn_finish(db, row, payload['hook_event_name'])
        # End events also release tools that never sent a matching write-after event.
        db.execute('DELETE FROM write_reservations WHERE ' + scope, args)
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


def preview_git(repo, *args, stdin=None):
    """Read Git's machine-readable output without refreshing or locking the index."""
    return subprocess.run(['git', '--no-optional-locks', '-C', str(repo), *args],
                          input=stdin, capture_output=True, timeout=15, check=False,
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
    return decode_preview_blob(blob.stdout, blob.returncode == 0)


def decode_preview_blob(content, available=True):
    """Apply the same UTF-8 and newline rules to single and batched reads."""
    try:
        text = content.decode('utf-8')
    except UnicodeError:
        return [False, '', False]
    return [available and chr(0) not in text, text.replace('\r\n', '\n').replace('\r', '\n'), True]


def committed_preview_texts(repo, revision, paths):
    """Resolve committed baselines in batches and bound each blob response."""
    paths = sorted(paths)
    if not paths:
        return {}
    if not revision:
        return {path: [True, '', False] for path in paths}
    # NUL framing preserves spaces and newlines in Git paths. Older Git uses the existing reader.
    refs = [os.fsencode(revision + ':' + path) for path in paths]
    metadata = preview_git(repo, 'cat-file', '--batch-check', '-Z', stdin=b'\0'.join(refs) + b'\0')
    if metadata.returncode:
        return {path: committed_preview_text(repo, revision, path) for path in paths}
    headers = metadata.stdout.rstrip(b'\0').split(b'\0')
    if len(headers) != len(paths):
        raise ValueError('Incomplete Git baseline metadata')
    result, blobs = {}, {}
    for path, ref, header in zip(paths, refs, headers):
        if header == ref + b' missing':
            result[path] = [True, '', False]
            continue
        oid, kind, size_field = header.split()
        size = int(size_field)
        if kind != b'blob' or size > 512 * 1024:
            result[path] = [False, '', False]
            continue
        blobs.setdefault((oid, size), []).append(path)

    # Share identical blobs and read at most 32 MiB of raw contents per subprocess.
    objects = list(blobs)
    for start in range(0, len(objects), 64):
        chunk = objects[start:start + 64]
        content = preview_git(repo, 'cat-file', '--batch', '-Z',
                              stdin=b'\0'.join(oid for oid, _ in chunk) + b'\0')
        content.check_returncode()
        cursor = 0
        for oid, size in chunk:
            separator = content.stdout.index(b'\0', cursor)
            end = separator + 1 + size
            expected = [oid, b'blob', str(size).encode('ascii')]
            if content.stdout[cursor:separator].split() != expected or content.stdout[end:end + 1] != b'\0':
                raise ValueError('Invalid Git baseline blob response')
            text = decode_preview_blob(content.stdout[separator + 1:end])
            for path in blobs[oid, size]:
                result[path] = text
            cursor = end + 1
    return result


def capture_tool_before(repo, payload):
    """Collect the observed text before a tool runs, with HEAD for previously clean files."""
    args = payload.get('tool_input') or {}
    args = {'command': args} if isinstance(args, str) else args
    shell = payload['tool_name'] in ('Bash', 'exec_command')
    repo = Path(repo).resolve()
    cwd = Path(args.get('workdir') or payload['cwd'])
    head = preview_git(repo, 'rev-parse', '--verify', 'HEAD')
    head.check_returncode()
    branch = preview_git(repo, 'rev-parse', '--abbrev-ref', 'HEAD')
    branch.check_returncode()
    files = {}
    for value in shell_preview_paths(repo) if shell else edit_paths(args):
        target = ((repo if shell else cwd) / value.strip()).resolve()
        if not target.is_relative_to(repo) or excluded_review_path(target):
            continue
        relative = target.relative_to(repo)
        if '.git' not in relative.parts:
            files[relative.as_posix()] = preview_text(target)
    return {'files': files, 'revision': head.stdout.decode('ascii').strip(),
            'branch': branch.stdout.decode('utf-8').strip()}


def register_tool(db, repo, batch, payload, state):
    """Remember overlapping tool windows in both directions for later attribution."""
    tool = payload.get('tool_use_id')
    shell = payload['tool_name'] in ('Bash', 'exec_command')
    if not tool:
        mark_turn_conflict(db, batch, '(write without a tool identifier)')
        return
    if db.execute('SELECT 1 FROM turn_tools WHERE batch=? AND tool=?', (batch, tool)).fetchone():
        return
    overlaps = []
    # Tools in the same turn belong to the same review. Only other batches compete for ownership.
    for peer in db.execute('SELECT * FROM turn_tools WHERE repo=? AND batch<>?', (repo, batch)).fetchall():
        peer_paths = None if peer['shell'] else list(json.loads(peer['before_state'])['files'])
        overlaps.append(peer_paths)
        recorded = json.loads(peer['overlaps'])
        recorded.append(None if shell else list(state['files']))
        db.execute('UPDATE turn_tools SET overlaps=? WHERE batch=? AND tool=?',
                   (json.dumps(recorded), peer['batch'], peer['tool']))
    db.execute('INSERT INTO turn_tools VALUES(?,?,?,?,?,?)',
               (batch, tool, repo, shell, json.dumps(state), json.dumps(overlaps)))
    if shell:
        audit(db, 'shell-pre', repo, batch, payload['session_id'], payload['turn_id'], tool)


def mark_turn_conflict(db, batch, relative, before=None, after=None):
    """Retain observed text for read-only review when write ownership is uncertain."""
    db.execute('''INSERT INTO turn_files(batch,path,before_text,after_text,conflict) VALUES(?,?,?,?,1)
                  ON CONFLICT(batch,path) DO UPDATE SET conflict=1,
                    before_text=COALESCE(turn_files.before_text,excluded.before_text),
                    after_text=COALESCE(excluded.after_text,turn_files.after_text)''',
               (batch, relative, json.dumps(before) if before is not None else None,
                json.dumps(after) if after is not None else None))


def capture_tool_after(repo, state, shell):
    """Read immutable baselines and current text before opening the session write transaction."""
    candidates = set(state['files'])
    if shell:
        candidates.update(shell_preview_paths(repo))
    targets = {}
    for relative in sorted(candidates):
        target = (repo / relative).resolve()
        if target.is_relative_to(repo) and not excluded_review_path(target):
            targets[relative] = target

    # Read immutable HEAD content only for paths without a captured working-tree baseline.
    baselines = committed_preview_texts(repo, state['revision'], targets.keys() - state['files'].keys())
    baselines.update(state['files'])
    changes = []
    for relative, target in targets.items():
        previous = baselines[relative]
        current = preview_text(target)
        if previous != current:
            changes.append((relative, previous, current))
    return changes


def native_patch_changes(payload):
    """Read only this tool's completed patch from the local Codex transcript."""
    transcript = payload.get('transcript_path')
    if payload.get('tool_name') != 'apply_patch' or not isinstance(transcript, str) or not transcript:
        return {}
    # Bound work on large conversations and ignore a line that is still being written.
    try:
        with Path(transcript).open('rb') as stream:
            size = stream.seek(0, os.SEEK_END)
            start = max(0, size - 2 * 1024 * 1024)
            stream.seek(start)
            if start:
                stream.readline()
            lines = stream.read().split(b'\n')
    except OSError:
        return {}
    for line in reversed(lines[:-1]):
        if b'"FileChange"' not in line:
            continue
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        data = event.get('payload') if isinstance(event, dict) else None
        item = data.get('item') if isinstance(data, dict) else None
        if not isinstance(item, dict):
            continue
        if (event.get('type') == 'event_msg' and data.get('type') == 'item_completed'
                and data.get('thread_id') == payload['session_id'] and data.get('turn_id') == payload['turn_id']
                and item.get('type') == 'FileChange' and item.get('id') == payload['tool_use_id']
                and item.get('status') == 'completed' and isinstance(item.get('changes'), dict)):
            return {os.path.normcase(path): change for path, change in item['changes'].items()}
    return {}


def restore_before(after, hunks):
    """Restore the original text using ordered, non-overlapping character ranges."""
    parts, cursor = [], 0
    for start, end, removed in hunks:
        parts.extend((after[cursor:start], removed))
        cursor = end
    parts.append(after[cursor:])
    return ''.join(parts)


def encode_native_before(previous, current, change):
    """Store the Codex patch as reverse edits only when it reproduces the captured baseline exactly."""
    if (not isinstance(change, dict) or change.get('type') != 'update' or change.get('move_path')
            or not previous[2] or not current[2] or not isinstance(change.get('unified_diff'), str)):
        return json.dumps(previous)
    # Codex's unified diff carries new-side line coordinates. Validate both content and hunk lengths.
    text = current[1]
    lines, cursor, hunks = [], 0, []
    for match in re.finditer('\n', text):
        lines.append(cursor)
        cursor = match.end()
    if cursor < len(text):
        lines.append(cursor)
    lines.append(len(text))
    removed, added, end = [], [], 0
    header = None
    patch_lines = change['unified_diff'].split('\n')
    if patch_lines[-1] == '':
        patch_lines.pop()
    # A sentinel closes the final hunk through the same checks used for earlier hunks.
    for line in patch_lines + ['@@ -0,0 +0,0 @@']:
        if line.startswith('@@'):
            if header is not None:
                first, old_count, new_count = header
                last = first + new_count
                if (first < 0 or last >= len(lines) or len(removed) != old_count or len(added) != new_count
                        or lines[first] < end or text[lines[first]:lines[last]] != ''.join(added)):
                    return json.dumps(previous)
                end = lines[last]
                hunks.append((lines[first], end, ''.join(removed)))
            match = re.fullmatch(r'@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?', line)
            if not match:
                return json.dumps(previous)
            old_count, new_start, new_count = (int(value) if value is not None else 1 for value in match.groups())
            header = (new_start - bool(new_count), old_count, new_count)
            removed, added = [], []
        elif header is not None and line[:1] in (' ', '+', '-'):
            if line[0] != '+':
                removed.append(line[1:] + '\n')
            if line[0] != '-':
                added.append(line[1:] + '\n')
        else:
            return json.dumps(previous)
    if not hunks or restore_before(text, hunks) != previous[1]:
        return json.dumps(previous)
    compact = json.dumps({'codex_reverse': hunks})
    return compact if len(compact) < len(previous[1]) else json.dumps(previous)


def recorded_before(row, after):
    """Read older full snapshots and recover the original text from experimental rows."""
    before = json.loads(row['before_text'])
    if isinstance(before, dict):
        return [True, restore_before(after[1], before['codex_reverse']), True]
    return before


def tool_preview(home, db, payload, before=False):
    """Accumulate paired writes and publish their observations in repository order."""
    tool = payload.get('tool_use_id')
    if not tool:
        return False
    windows = db.execute('''SELECT w.* FROM turn_tools w JOIN turn_batches b ON b.batch=w.batch
                            WHERE b.session=? AND b.turn=? AND w.tool=?''',
                         (payload['session_id'], payload['turn_id'], tool)).fetchall()
    with db:
        if not windows and payload.get('tool_name') in ('Bash', 'exec_command'):
            # Record mismatched IDs only when this turn actually has an open Shell window.
            unmatched = db.execute('''SELECT DISTINCT w.repo,w.batch FROM turn_tools w
                                      JOIN turn_batches b ON b.batch=w.batch
                                      WHERE b.session=? AND b.turn=? AND w.shell=1''',
                                   (payload['session_id'], payload['turn_id'])).fetchall()
            for window in unmatched:
                audit(db, 'shell-post-unmatched', window['repo'], window['batch'],
                      payload['session_id'], payload['turn_id'], tool)
    native = native_patch_changes(payload) if windows and (home / 'experimental-codex-diff').is_file() else {}
    for window in windows:
        repo, batch = Path(window['repo']).resolve(), window['batch']
        # Keep pre/post boundaries ordered within a worktree while allowing other repos to proceed.
        with repository_finish_lock(home, window['repo']):
            state = json.loads(window['before_state'])
            observed = capture_tool_after(repo, state, window['shell'])
            with db:
                db.execute('BEGIN IMMEDIATE')
                active = db.execute('SELECT overlaps FROM turn_tools WHERE batch=? AND tool=?',
                                    (batch, tool)).fetchone()
                # Stop or a duplicate post event may already have closed this tool while I/O ran.
                if not active:
                    continue
                overlaps = json.loads(active['overlaps'])
                unknown_writer = None in overlaps
                overlapping_paths = {path.casefold() for paths in overlaps if paths is not None for path in paths}
                for relative, previous, current in observed:
                    # Unsupported content and uncertain ownership cannot drive an automatic rollback.
                    if not previous[0] or not current[0]:
                        mark_turn_conflict(db, batch, relative)
                        continue
                    saved = db.execute('SELECT * FROM turn_files WHERE batch=? AND path=?',
                                       (batch, relative)).fetchone()
                    last = json.loads(saved['after_text']) if saved else None
                    conflicted = bool(unknown_writer or relative.casefold() in overlapping_paths
                                      or (saved and (saved['conflict'] or last != previous)))
                    # A reverse patch refers to the saved after text. Recover it before replacing that text.
                    if saved and saved['before_text'] and saved['before_text'].startswith('{'):
                        db.execute('UPDATE turn_files SET before_text=? WHERE batch=? AND path=?',
                                   (json.dumps(recorded_before(saved, last)), batch, relative))
                    if conflicted:
                        mark_turn_conflict(db, batch, relative, previous, current)
                    else:
                        native_change = native.get(os.path.normcase(str(repo / relative))) if not saved else None
                        db.execute('''INSERT INTO turn_files(batch,path,before_text,after_text) VALUES(?,?,?,?)
                                      ON CONFLICT(batch,path) DO UPDATE SET after_text=excluded.after_text''',
                                   (batch, relative, encode_native_before(previous, current, native_change), json.dumps(current)))
                # Read the whole turn before finalization can remove its recorded rows.
                preview = turn_preview_files(db, batch) if observed else None
                db.execute('DELETE FROM turn_tools WHERE batch=? AND tool=?', (batch, tool))
                if window['shell']:
                    audit(db, 'shell-post', window['repo'], batch, payload['session_id'], payload['turn_id'], tool)
            # The captured review is durable even if the disposable live notice cannot be written.
            if preview is not None:
                notices = home / 'live-review'
                notices.mkdir(exist_ok=True)
                atomic_preview_json(notices / (batch + '.json'),
                                    {'batch': batch, 'repository': str(repo), 'files': preview})
    return False


def turn_preview_files(db, batch):
    """Return the net text changes for the active turn in the same order as the final review."""
    files = []
    for row in db.execute('SELECT * FROM turn_files WHERE batch=? ORDER BY path', (batch,)):
        # Rows without both observations are diagnostic only. A change undone in this turn drops out.
        if row['before_text'] is None or row['after_text'] is None:
            continue
        after = json.loads(row['after_text'])
        before = recorded_before(row, after)
        if before != after:
            files.append({'path': row['path'], 'before': before[1], 'after': after[1],
                          'hadBefore': before[2], 'hasAfter': after[2], 'conflicted': bool(row['conflict'])})
    return files


def export_turn(db, folder, batch, baseline):
    """Build IDEA snapshots from recorded text, without reading the current checkout."""
    files, conflicts, conflict_files = [], [], []
    for row in db.execute('SELECT * FROM turn_files WHERE batch=? ORDER BY path', (batch,)):
        relative = row['path']
        if row['conflict']:
            conflicts.append(relative)
        # Keep conflict observations apart so older plugins still exclude them from rollback.
        if row['before_text'] is None or row['after_text'] is None:
            continue
        after = json.loads(row['after_text'])
        before = recorded_before(row, after)
        if before == after:
            continue
        for side, captured in (('before', before), ('after', after)):
            if captured[2]:
                directory = 'conflict-' + side if row['conflict'] else side
                path = folder / directory / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(captured[1].encode('utf-8'))
        (conflict_files if row['conflict'] else files).append(relative)
    atomic_preview_json(folder / 'review.json', {
        'Files': files, 'Conflicts': conflicts, 'ConflictFiles': conflict_files,
        'Head': baseline['Head'], 'Branch': baseline['Branch'],
        'EndHead': baseline['Head'], 'EndBranch': baseline['Branch'],
    })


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
            baselines = committed_preview_texts(repo, state['revision'], job['after'].keys() - state['files'].keys())
            for relative, current in job['after'].items():
                previous = state['files'][relative] if relative in state['files'] else baselines[relative]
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
    if event in ('UserPromptSubmit', 'PreToolUse') and not isinstance(payload.get('cwd'), str):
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
        'turnBatches': [dict(row) for row in db.execute('SELECT * FROM turn_batches')],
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
    parser.add_argument('--retry-export', nargs=2, metavar=('REPOSITORY', 'BATCH'),
                        help='Retry one failed export using its saved snapshot.')
    parser.add_argument('--select-repositories', nargs='+', metavar='SESSION_OR_REPOSITORY',
                        help='Set Shell review scope for a session ID. Supply only the ID to clear it.')
    args = parser.parse_args()
    home = args.home.resolve()
    if args.select_repositories:
        session, *paths = args.select_repositories
        roots = [review_repository(Path(path).resolve()) for path in paths]
        if any(root is None for root in roots):
            parser.error('Each selected directory must belong to a Git repository outside the Codex runtime.')
        with connect(home) as db:
            # Replacing the selection leaves already recorded batches available for normal finalization.
            if roots:
                db.execute('INSERT OR REPLACE INTO session_repositories VALUES (?, ?)',
                           (session, json.dumps(sorted(set(roots)))))
            else:
                db.execute('DELETE FROM session_repositories WHERE session=?', (session,))
        return
    if args.force_finish:
        settings = json.loads((home / 'hook-settings.json').read_text(encoding='utf-8-sig'))
        repo, batch = args.force_finish
        force_finish_batch(home, settings, os.path.normcase(os.path.realpath(repo)), batch)
        return
    if args.retry_export:
        # A batch is a direct child of the local snapshot directory.
        repo, batch = args.retry_export
        if batch in ('', '.', '..') or Path(batch).name != batch or Path(batch).drive:
            parser.error('Invalid batch name.')
        settings = json.loads((home / 'hook-settings.json').read_text(encoding='utf-8-sig'))
        with closing(connect(home)) as db:
            drain_finish_jobs(home, settings, db, retry=(os.path.normcase(os.path.realpath(repo)), batch))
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
    # Classify Shell commands only before execution. Post events must use the stored tool ID.
    if payload['hook_event_name'] == 'PreToolUse' and payload.get('tool_name') in ('Bash', 'exec_command'):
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
            try:
                if tool_preview(home, db, payload, before=False):
                    launch_worker(home, '--drain-previews')
            finally:
                release_tool(db, payload)
            print('{}')
            return
        drain_end_requests(home, db)
        if payload['hook_event_name'] == 'PreToolUse':
            try:
                # Reserve and capture the same worktrees using one resolution for this invocation.
                roots = write_repositories(payload, db)
                reserve_tool(db, payload, roots=roots)
                joined, failures = begin(db, home, settings, payload, roots=roots)
            except EndSnapshotPending as error:
                release_tool(db, payload)
                print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',
                    'permissionDecision': 'deny', 'permissionDecisionReason': str(error)}}))
                return
            except BaseException:
                release_tool(db, payload)
                raise
            if db.execute('SELECT 1 FROM finish_jobs LIMIT 1').fetchone():
                launch_worker(home, '--drain')
            if failures:
                release_tool(db, payload)
                print(json.dumps({'systemMessage': 'Batch hook recording failed: ' + '; '.join(failures)}))
                return
            if joined:
                print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',
                    'additionalContext': 'Automatic IDEA batch hooks already captured/joined these repository baselines: '
                    + json.dumps(joined) + '. Do not run manual Start/Finish for these repositories. '
                    'Stop queues only batches owned by this session and turn. '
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
