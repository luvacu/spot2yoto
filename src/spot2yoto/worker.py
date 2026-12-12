"""Single-host dispatcher with persistent queue and cooperative shutdown."""

from __future__ import annotations

import logging
import signal
import sys
import threading
import time
import uuid
from datetime import UTC

from .config import Settings
from .contracts import RunResult
from .locks import FileLock, LockBusy
from .reporting import Reporter
from .state import StateDB


class Worker:
    def __init__(self, settings, service_factory=None, clock=time.time):
        self.settings = settings
        self.clock = clock
        self.instance_id = str(uuid.uuid4())
        self.started_at = int(clock())
        self.stop_event = threading.Event()
        self.active_run_id = None
        self.service_factory = service_factory
        self.recovered = False

    def heartbeat(self):
        with StateDB(self.settings.db_path) as db:
            db.heartbeat(
                self.instance_id, self.started_at, int(self.clock()), self.active_run_id
            )

    def dispatch(self):
        now = int(self.clock())
        try:
            with (
                FileLock(self.settings.data_dir / "sync.lock", blocking=False),
                StateDB(self.settings.db_path) as db,
            ):
                if not self.recovered:
                    db.recover_running(now)
                    self.recovered = True
                if self.stop_event.is_set():
                    return
                request, revision = db.claim_next(now)
                if request is None:
                    return
                consumes = revision is not None
                self.active_run_id = request.id
                db.conn.execute(
                    "UPDATE worker_status SET last_progress=?,active_run_id=? WHERE id=1",
                    (now, request.id),
                )
                try:
                    if self.service_factory is None:
                        from .service import SyncService

                        service = SyncService(self.settings, db)
                    else:
                        service = self.service_factory(self.settings, db)
                    result = service.execute(
                        request, Reporter(db, request.id), self.stop_event.is_set
                    )
                    if self.stop_event.is_set():
                        result = RunResult("interrupted", "interrupted")
                except Exception:  # noqa: BLE001 - prevent provider exceptions escaping into scheduler logs
                    result = RunResult("failed", "internal_error")
                finally:
                    self.active_run_id = None
                db.finish(request.id, result, int(self.clock()))
                db.conn.execute(
                    "UPDATE worker_status SET last_progress=?,active_run_id=NULL WHERE id=1",
                    (int(self.clock()),),
                )
                if consumes:
                    db.advance_schedule(int(self.clock()), revision)
        except LockBusy:
            return

    def prune(self):
        with StateDB(self.settings.db_path) as db:
            db.prune(int(self.clock()))

    def run(self):
        from datetime import datetime

        from apscheduler.events import EVENT_JOB_ERROR
        from apscheduler.schedulers.background import BackgroundScheduler

        logging.getLogger("apscheduler").setLevel(logging.CRITICAL)
        failed = threading.Event()
        with FileLock(self.settings.data_dir / "worker.lock", blocking=False):
            self.heartbeat()
            scheduler = BackgroundScheduler(timezone="UTC")

            def on_error(event):
                if event.job_id in {"dispatch", "heartbeat"}:
                    failed.set()
                    self.stop_event.set()

            scheduler.add_listener(on_error, EVENT_JOB_ERROR)
            scheduler.add_job(
                self.heartbeat,
                "interval",
                seconds=15,
                id="heartbeat",
                max_instances=1,
                coalesce=True,
                misfire_grace_time=30,
            )
            scheduler.add_job(
                self.prune,
                "interval",
                hours=1,
                id="prune",
                max_instances=1,
                coalesce=True,
            )
            scheduler.add_job(
                self.dispatch,
                "interval",
                seconds=5,
                id="dispatch",
                max_instances=1,
                coalesce=True,
                misfire_grace_time=30,
                next_run_time=datetime.now(UTC),
            )
            scheduler.start()
            try:
                while not self.stop_event.wait(1):
                    if not scheduler.running:
                        failed.set()
                        break
            finally:
                scheduler.shutdown(wait=True)
            if failed.is_set():
                raise RuntimeError("Worker scheduler failed")


def healthcheck(settings, now=None):
    try:
        with StateDB(settings.db_path) as db:
            row = db.conn.execute(
                "SELECT heartbeat,instance_id FROM worker_status WHERE id=1"
            ).fetchone()
            current = int(time.time()) if now is None else now
            return bool(
                row
                and row["instance_id"]
                and row["heartbeat"]
                and 0 <= current - row["heartbeat"] <= 90
            )
    except (OSError, RuntimeError):
        return False


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    settings = Settings.load()
    if sys.argv[1:] == ["--healthcheck"]:
        raise SystemExit(0 if healthcheck(settings) else 1)
    worker = Worker(settings)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: worker.stop_event.set())
    worker.run()


if __name__ == "__main__":
    main()
