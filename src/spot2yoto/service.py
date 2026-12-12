"""Run one durable request in the worker, isolating independent Yoto accounts."""

from __future__ import annotations

import sqlite3
import time
from collections import Counter
from collections.abc import Callable
from functools import partial

from .config import Settings
from .contracts import RunRequest, RunResult
from .exceptions import AuthError, YotoAPIError
from .reporting import Reporter
from .spotify import get_spotify_client
from .state import StateDB
from .sync import sync_account
from .tokens import Credentials
from .yoto_client import YotoClient

_DONE = {"updated", "unchanged", "previewed", "restored"}


class SyncService:
    def __init__(self, settings: Settings, db: StateDB):
        self.settings = settings
        self.db = db
        self.credentials = Credentials(settings, db)

    def execute(
        self,
        request: RunRequest,
        reporter: Reporter,
        stop_requested: Callable[[], bool],
    ) -> RunResult:
        deadline = time.monotonic() + 7200

        def cancelled():
            return stop_requested() or time.monotonic() >= deadline

        def finish(status, reason=None):
            reporter.emit(
                "run_finished",
                "info" if status == "success" else "warning",
                outcome=status,
                reason=reason,
                count=sum(counts.values()),
            )
            return RunResult(status, reason, dict(counts))

        counts = Counter()
        target = request.target or {}
        accounts = [
            a
            for a in self.credentials.connections("yoto")
            if not target.get("account_id") or target["account_id"] == a["id"]
        ]
        spotify = self.credentials.connections("spotify")
        sp = None
        reporter.emit("run_started", "info", total=len(accounts))
        if cancelled():
            return finish("interrupted", "interrupted")
        if not accounts:
            return finish("failed", "auth_required")
        if not target.get("backup_id"):
            if not spotify or spotify[0]["status"] != "connected":
                return finish("failed", "auth_required")
            try:
                sp = get_spotify_client(
                    partial(self.credentials.access_token, spotify[0]["id"])
                )
            except AuthError:
                return finish("failed", "auth_required")

        failures = []
        completed = 0
        for account in accounts:
            if cancelled():
                return finish("interrupted", "interrupted")
            ident = account["id"]
            reporter.emit(
                "account_started", "info", account_id=ident, stage="discovery"
            )
            results = []
            problem = None
            try:
                if account["status"] != "connected":
                    raise AuthError("Reconnect required")
                with YotoClient(partial(self.credentials.access_token, ident)) as yoto:
                    results = sync_account(
                        self.db,
                        request,
                        reporter,
                        cancelled,
                        ident,
                        sp,
                        yoto,
                        self.settings,
                    )
            except (sqlite3.Error, OSError):
                raise
            except AuthError:
                problem = "auth_required"
            except YotoAPIError as exc:
                problem = {
                    401: "auth_required",
                    403: "permission_denied",
                    429: "rate_limited",
                }.get(exc.status_code, "source_incomplete")
            except Exception:  # noqa: BLE001 - prevent provider exceptions escaping
                # Third party exceptions can include signed URLs or response bodies.
                problem = "internal_error"

            good = 0
            for card in results:
                counts[card.outcome] += 1
                self.db.record_card(
                    request.id,
                    ident,
                    card.card_id,
                    card.outcome,
                    {
                        "title": card.title,
                        "error_code": card.error_code,
                        "counts": card.counts,
                        "diff": card.diff,
                    },
                )
                if card.outcome in _DONE:
                    good += 1
                else:
                    problem = card.error_code or "internal_error"
                reporter.emit(
                    "card_finished",
                    "info" if card.outcome in _DONE else "warning",
                    account_id=ident,
                    card_id=card.card_id,
                    outcome=card.outcome,
                    error_code=card.error_code,
                )
            if not results and target.get("card_id") and not problem:
                problem = "remote_changed"
            if problem:
                failures.append(problem)
            completed += good
            status = ("partial" if good else "failed") if problem else "success"
            reason = problem or ("no_matches" if not results else None)
            self.db.record_account(
                request.id,
                ident,
                status,
                {"label": account["label"], "error_code": reason},
            )
            reporter.emit(
                "account_finished",
                "warning" if problem else "info",
                account_id=ident,
                outcome=status,
                count=len(results),
                reason=reason,
            )
        if cancelled():
            return finish("interrupted", "interrupted")
        if failures:
            return finish("partial" if completed else "failed", failures[0])
        return finish("success", None if completed else "no_matches")
