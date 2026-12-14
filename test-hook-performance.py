"""Verify shell snapshot content and concurrent capture using disposable repositories."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
from threading import Event
from time import perf_counter
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("hook", Path(__file__).with_name("codex-batch-hooks.py"))
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)


def git(repository, *args):
    return subprocess.run(["git", "-C", str(repository), *args], check=True, capture_output=True).stdout


def create_repository(repository, files):
    repository.mkdir()
    git(repository, "init", "-q")
    (repository / ".gitattributes").write_bytes(b"*.txt text eol=lf\n")
    for name, content in files.items():
        (repository / name).write_bytes(content)
    git(repository, "add", ".")
    git(repository, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")


def payload(repository, session, tools=None):
    return dict(session_id=session, turn_id="turn", tool_use_id=session, cwd=str(repository),
                tool_name="exec_command" if tools is None else "apply_patch",
                tool_input={"command": "python fixture.py"} if tools is None else {"patch": tools})


def begin(db, runtime, event):
    batches, failures = hook.begin(db, runtime, {}, event)
    assert not failures and len(batches) == 1, (batches, failures)
    return batches[0]["batch"]


def persist(db, runtime, batch, *events):
    for event in events:
        hook.end(db, dict(event, hook_event_name="Stop"))
    hook.drain_finish_jobs(runtime, {}, db)
    folder = runtime / "review-batches" / batch
    return folder, json.loads((folder / "review.json").read_text(encoding="utf-8"))


def bulk_snapshot(root, count):
    names = [f"text {i:03d}.txt" for i in range(count)]
    before = (b"original text\n" * 300) + b"old\n"
    after = before.replace(b"old\n", b"new\n")
    files = dict.fromkeys(names, before) | {
        "delete.txt": b"delete me\n", "dirty.txt": b"committed\n",
        "large.txt": b"x" * (512 * 1024 + 1), "binary.txt": b"nul\0byte",
        "invalid.txt": b"invalid \xff\n",
    }
    repo, runtime = root / f"bulk-{count}", root / f"run-{count}"
    create_repository(repo, files)
    (repo / "dirty.txt").write_bytes(b"pre-existing\n")
    event = payload(repo, "bulk")
    real_git = hook.preview_git
    calls = []

    def record_git(repository, *args, **kwargs):
        calls.append(args[0])
        return real_git(repository, *args, **kwargs)

    with closing(hook.connect(runtime)) as db:
        batch = begin(db, runtime, event)
        for name in names:
            (repo / name).write_bytes(after)
        (repo / "new.txt").write_bytes(b"added\n")
        (repo / "delete.txt").unlink()
        for name in ("dirty.txt", "large.txt", "binary.txt", "invalid.txt"):
            (repo / name).write_bytes(b"changed\n")
        start = perf_counter()
        with patch.object(hook, "preview_git", record_git):
            hook.tool_preview(runtime, db, event)
        elapsed = perf_counter() - start
        folder, manifest = persist(db, runtime, batch, event)
        assert manifest["Files"] == sorted(names + ["delete.txt", "dirty.txt", "new.txt"])
        assert manifest["Conflicts"] == ["binary.txt", "invalid.txt", "large.txt"]
        assert manifest["ConflictFiles"] == []
        for name in names:
            assert (folder / "before" / name).read_bytes() == before
            assert (folder / "after" / name).read_bytes() == after
        assert (folder / "before" / "dirty.txt").read_bytes() == b"pre-existing\n"
        assert (folder / "before" / "delete.txt").read_bytes() == b"delete me\n"
        assert not (folder / "after" / "delete.txt").exists()
        assert (folder / "after" / "new.txt").read_bytes() == b"added\n"
        assert not (folder / "before" / "new.txt").exists()
        print(f"{count} text edits plus 6 edge cases: PostToolUse {elapsed:.3f}s, cat-file {calls.count('cat-file')}", flush=True)
        assert calls.count("cat-file") <= 4, calls


def parallel_repositories(root, phase):
    slow, fast = root / f"slow-{phase}", root / f"fast-{phase}"
    runtime = root / f"parallel-{phase}"
    for repo in (slow, fast):
        create_repository(repo, {"a.txt": b"before\n"})
    events = [payload(slow, "slow"), payload(fast, "fast")]
    reached, release = Event(), Event()
    real_scan = hook.shell_preview_paths

    def slow_scan(repository):
        if repository == slow:
            reached.set()
            assert release.wait(15), "test did not release the slow scan"
        return real_scan(repository)

    def run_slow():
        with closing(hook.connect(runtime)) as db:
            if phase == "pre":
                begin(db, runtime, events[0])
            else:
                hook.tool_preview(runtime, db, events[0])

    def run_fast():
        with closing(hook.connect(runtime)) as db:
            batch = begin(db, runtime, events[1])
            (fast / "a.txt").write_bytes(b"fast edit\n")
            hook.tool_preview(runtime, db, events[1])
            folder, manifest = persist(db, runtime, batch, events[1])
            assert manifest["Files"] == ["a.txt"] and not manifest["Conflicts"]
            assert (folder / "after" / "a.txt").read_bytes() == b"fast edit\n"

    if phase == "post":
        with closing(hook.connect(runtime)) as db:
            begin(db, runtime, events[0])
        (slow / "a.txt").write_bytes(b"slow edit\n")
    # A different repo must complete a full review while slow Git I/O is paused.
    with patch.object(hook, "shell_preview_paths", slow_scan), ThreadPoolExecutor(2) as pool:
        waiting = pool.submit(run_slow)
        try:
            assert reached.wait(5)
            pool.submit(run_fast).result(timeout=5)
        finally:
            release.set()
        waiting.result()
    print(f"PASS different repos during {phase}-write capture", flush=True)


def overlapping_patches(root):
    repo, runtime = root / "overlap", root / "overlap-runtime"
    create_repository(repo, dict.fromkeys(("a.txt", "b.txt", "c.txt"), b"one\ntwo\n"))
    left = payload(repo, "left", "*** Update File: a.txt\n*** Update File: b.txt")
    right = payload(repo, "right", "*** Update File: b.txt\n*** Update File: c.txt")
    with closing(hook.connect(runtime)) as db:
        left_batch = begin(db, runtime, left)
        right_batch = begin(db, runtime, right)
        (repo / "a.txt").write_bytes(b"A\ntwo\n")
        (repo / "b.txt").write_bytes(b"A\nB\n")
        (repo / "c.txt").write_bytes(b"one\nB\n")
        for event in (left, right):
            hook.tool_preview(runtime, db, event)
        for batch, owned in ((left_batch, "a.txt"), (right_batch, "c.txt")):
            folder, manifest = persist(db, runtime, batch, left, right)
            assert manifest["Files"] == [owned] and manifest["ConflictFiles"] == ["b.txt"]
            assert manifest["Conflicts"] == ["b.txt"]
            assert (folder / "conflict-after" / "b.txt").read_bytes() == b"A\nB\n"
            notice = json.loads((runtime / "live-review" / (batch + ".json")).read_text(encoding="utf-8"))
            assert {item["path"]: item["conflicted"] for item in notice["files"]} == {owned: False, "b.txt": True}
    print("PASS overlapping patches retain independent files and conflict observations", flush=True)


with tempfile.TemporaryDirectory(prefix="codex-hook-regressions-") as temporary:
    root = Path(temporary).resolve()
    for size in (1, 20, 100):
        bulk_snapshot(root, size)
    overlapping_patches(root)
    for stage in ("pre", "post"):
        parallel_repositories(root, stage)
