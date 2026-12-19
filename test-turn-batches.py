"""Exercise isolated turn reviews against a disposable Git worktree."""
import importlib.util
import json
import shutil
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path

spec = importlib.util.spec_from_file_location("hook", Path(__file__).with_name("codex-batch-hooks.py"))
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)

with tempfile.TemporaryDirectory() as temporary:
    root = Path(temporary)
    repo, home = root / "repo", root / "runtime"
    repo.mkdir()
    home.mkdir()
    shutil.copyfile(Path(__file__).with_name("Review-CodexBatch.ps1"), home / "Review-CodexBatch.ps1")
    settings = {"powershell": shutil.which("pwsh")}

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

    git("init", "-q")
    for name in ("one.txt", "two.txt", "race.txt"):
        (repo / name).write_text("original\n", encoding="utf-8")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "initial")
    repo_key = hook.review_repository(repo)

    with closing(hook.connect(home)) as db:
        def start(session, tool, name, turn_kind="apply_patch"):
            payload = dict(session_id=session, turn_id="turn", tool_name=turn_kind, tool_use_id=tool,
                           cwd=str(repo), tool_input={"path": name})
            joined, errors = hook.begin(db, home, settings, payload)
            assert not errors
            return payload, joined[0]["batch"] if joined else None

        def stop(session):
            hook.end(db, dict(session_id=session, turn_id="turn", hook_event_name="Stop"))

        def manifest(batch):
            return json.loads((home / "review-batches" / batch / "review.json").read_text(encoding="utf-8"))

        # Upgrade from a shared batch. Its end is pinned before a new turn can write.
        hook.snapshot(home, settings, "Start", repo_key, "old-shared")
        with db:
            db.execute("INSERT INTO batches(repo,batch,started) VALUES(?,?,?)", (repo_key, "old-shared", hook.now()))
            db.execute("INSERT INTO members(repo,session,turn,entered) VALUES(?,?,?,?)",
                       (repo_key, "legacy", "stale", hook.now()))
        (repo / "one.txt").write_text("legacy\n", encoding="utf-8")
        a, aid = start("a", "1", "one.txt")
        b, bid = start("b", "2", "two.txt")
        assert len({aid, bid, "old-shared"}) == 3
        (repo / "one.txt").write_text("turn a\n", encoding="utf-8")
        hook.tool_preview(home, db, a)
        (repo / "two.txt").write_text("turn b\n", encoding="utf-8")
        hook.tool_preview(home, db, b)
        stop("a")
        assert db.execute("SELECT batch FROM turn_batches").fetchone()["batch"] == bid
        assert not (home / "review-batches" / aid / "review.json").exists()
        stop("b")
        hook.drain_finish_jobs(home, settings, db)
        assert manifest(aid)["Files"] == ["one.txt"]
        assert manifest(bid)["Files"] == ["two.txt"]
        assert (home / "review-batches" / "old-shared" / "after" / "one.txt").read_text() == "legacy\n"

        # Live notices must retain the first tool's files when IDEA polls after a later tool.
        first, batch = start("cumulative", "preview-1", "one.txt")
        notice = home / "live-review" / (batch + ".json")
        (repo / "one.txt").write_text("preview one\n", encoding="utf-8")
        hook.tool_preview(home, db, first)
        assert [row["path"] for row in json.loads(notice.read_text(encoding="utf-8"))["files"]] == ["one.txt"]

        shell = dict(first, tool_name="exec_command", tool_use_id="preview-2",
                     tool_input={"command": "python update_files.py"})
        joined, errors = hook.begin(db, home, settings, shell)
        assert not errors and all(row["batch"] == batch for row in joined)
        (repo / "two.txt").write_text("preview two\n", encoding="utf-8")
        hook.tool_preview(home, db, shell)
        rows = json.loads(notice.read_text(encoding="utf-8"))["files"]
        assert [(row["path"], row["before"], row["after"]) for row in rows] == [
            ("one.txt", "turn a\n", "preview one\n"), ("two.txt", "turn b\n", "preview two\n")]

        # Reverting a file to its original text removes it from the live and final review.
        undo, _ = start("cumulative", "preview-3", "one.txt")
        (repo / "one.txt").write_text("turn a\n", encoding="utf-8")
        hook.tool_preview(home, db, undo)
        assert [row["path"] for row in json.loads(notice.read_text(encoding="utf-8"))["files"]] == ["two.txt"]
        stop("cumulative")
        hook.drain_finish_jobs(home, settings, db)
        assert manifest(batch)["Files"] == ["two.txt"]

        a, aid = start("c", "3", "race.txt")
        b, bid = start("d", "4", "race.txt")
        (repo / "race.txt").write_text("first writer\n", encoding="utf-8")
        hook.tool_preview(home, db, a)
        (repo / "race.txt").write_text("second writer\n", encoding="utf-8")
        hook.tool_preview(home, db, b)
        stop("c")
        original_worker = hook.launch_worker
        hook.launch_worker = lambda *_: None
        try:
            hook.force_finish_batch(home, settings, repo_key, bid)
        finally:
            hook.launch_worker = original_worker
        hook.drain_finish_jobs(home, settings, db)
        assert all(manifest(batch)["Conflicts"] == ["race.txt"] and not manifest(batch)["Files"]
                   for batch in (aid, bid))
        # Conflicting edits stay inspectable without being classified as owned changes.
        for batch, text in ((aid, "first writer\n"), (bid, "second writer\n")):
            folder = home / "review-batches" / batch
            assert manifest(batch)["ConflictFiles"] == ["race.txt"]
            assert (folder / "conflict-before" / "race.txt").read_text() == "original\n"
            assert (folder / "conflict-after" / "race.txt").read_text() == text
        preview = json.loads((home / "live-review" / (aid + ".json")).read_text(encoding="utf-8"))
        assert preview["files"][0]["conflicted"] is True
        assert preview["files"][0]["after"] == "first writer\n"

        # Real hook admission waits only for a competing writer, and recovers on Stop.
        first = dict(session_id="queue-a", turn_id="turn", tool_use_id="queue-1",
                     tool_name="apply_patch", cwd=str(repo), tool_input={"path": "one.txt"})
        disjoint = dict(first, session_id="queue-b", tool_use_id="queue-2", tool_input={"path": "two.txt"})
        shell = dict(first, session_id="queue-c", tool_use_id="queue-3",
                     tool_name="exec_command", tool_input={"command": "python write.py"})
        assert hook.reserve_tool(db, first, wait_seconds=0)
        assert hook.reserve_tool(db, disjoint, wait_seconds=0)
        assert not hook.reserve_tool(db, shell, wait_seconds=0)
        for session in ("queue-a", "queue-b", "queue-c"):
            stop(session)
        assert hook.reserve_tool(db, dict(shell, session_id="queue-d"), wait_seconds=0)
    print("PASS: legacy boundary, independent turns, async export, overlapping file conflict, force finish")
