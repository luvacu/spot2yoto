from pathlib import Path

from spot2yoto.config import Settings
from spot2yoto.contracts import RunRequest, RunResult
from spot2yoto.state import StateDB
from spot2yoto.worker import Worker, healthcheck


def test_dispatch_coalesces_due_slots_and_preserves_edit(tmp_path):
    settings = Settings(data_dir=tmp_path)
    now = [100]
    seen = []

    class Service:
        def execute(self, request, reporter, stop_requested):
            seen.append(request)
            with StateDB(settings.db_path) as db:
                assert db.update_schedule(True, 2, 1, now[0])
            return RunResult("success")

    worker = Worker(settings, lambda settings, db: Service(), lambda: now[0])
    with StateDB(settings.db_path) as db:
        assert db.update_schedule(True, 7, 0, 100)
    now[0] += 7 * 3600 * 3
    worker.dispatch()
    assert len(seen) == 1 and seen[0].trigger == "scheduled"
    with StateDB(settings.db_path) as db:
        assert db.read_schedule()["next_due"] == now[0] + 7200
        assert db.conn.execute("SELECT status FROM runs").fetchone()[0] == "success"
    worker.heartbeat()
    assert healthcheck(settings, now[0])
    assert not healthcheck(settings, now[0] + 91)


def test_preview_does_not_consume_due_schedule(tmp_path):
    settings = Settings(data_dir=tmp_path)
    now = 4000

    class Service:
        def execute(self, request, reporter, stop_requested):
            return RunResult("success")

    with StateDB(settings.db_path) as db:
        assert db.update_schedule(True, 1, 0, 100)
        preview = RunRequest("preview", "manual", "preview", None, 200)
        db.enqueue_or_get(preview)
    worker = Worker(settings, lambda settings, db: Service(), lambda: now)
    worker.dispatch()
    with StateDB(settings.db_path) as db:
        assert db.read_schedule()["next_due"] == 3700
    worker.dispatch()
    with StateDB(settings.db_path) as db:
        assert db.read_schedule()["next_due"] == 7300
        assert db.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 2


def _check_lock(path, output):
    from spot2yoto.locks import FileLock, LockBusy

    try:
        with FileLock(Path(path), blocking=False):
            output.put("acquired")
    except LockBusy:
        output.put("busy")


def test_process_lock_excludes_other_process(tmp_path):
    import multiprocessing

    from spot2yoto.locks import FileLock

    context = multiprocessing.get_context("spawn")
    output = context.Queue()
    path = tmp_path / "sync.lock"
    with FileLock(path):
        child = context.Process(target=_check_lock, args=(str(path), output))
        child.start()
        child.join(10)
        assert child.exitcode == 0
        assert output.get(timeout=2) == "busy"
    child = context.Process(target=_check_lock, args=(str(path), output))
    child.start()
    child.join(10)
    assert child.exitcode == 0
    assert output.get(timeout=2) == "acquired"


def test_scheduler_job_failure_stops_worker(tmp_path, monkeypatch):
    import pytest

    settings = Settings(data_dir=tmp_path)
    worker = Worker(settings)

    def fail():
        raise OSError("recognizable secret")

    monkeypatch.setattr(worker, "dispatch", fail)
    with pytest.raises(RuntimeError, match="scheduler failed"):
        worker.run()


def test_event_updates_progress_only_for_active_run(tmp_path):
    from spot2yoto.reporting import Reporter

    with StateDB(tmp_path / "state.db") as db:
        req = RunRequest("run", "manual", "sync", None, 100)
        db.enqueue_or_get(req)
        db.conn.execute(
            "UPDATE worker_status SET active_run_id='run',last_progress=1 WHERE id=1"
        )
        Reporter(db, "run").emit("progress", "info", count=1)
        assert (
            db.conn.execute("SELECT last_progress FROM worker_status").fetchone()[0] > 1
        )
