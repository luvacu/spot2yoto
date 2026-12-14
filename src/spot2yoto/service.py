"""Run one durable request in the worker."""

from __future__ import annotations

import sqlite3
import time
from collections import Counter
from collections.abc import Callable
from functools import partial

from .config import Settings
from .contracts import RunRequest, RunResult
from .exceptions import AuthError, YotoAPIError, provider_error_code
from .reporting import Reporter
from .spotify import get_spotify_client
from .state import StateDB
from .sync import sync_account
from .tokens import Credentials
from .yoto_client import YotoClient

_SUCCEEDED = {"updated", "previewed", "restored"}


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
                {"success": "info", "failed": "error"}.get(status, "warning"),
                outcome=status,
                reason=reason,
                count=sum(counts.values()),
            )
            return RunResult(status, reason, dict(counts))

        def connection_failed(provider, reason="auth_required"):
            reporter.emit(
                "connection_failed",
                "error",
                provider=provider,
                step="authorize_connection",
                error_code=reason,
            )
            return finish("failed", reason)

        counts = Counter()
        target = request.target or {}
        yoto_connections = self.credentials.connections("yoto")
        accounts = [
            a
            for a in yoto_connections
            if not target.get("account_id") or target["account_id"] == a["id"]
        ]
        spotify = self.credentials.connections("spotify")
        sp = None
        reporter.emit("run_started", "info", total=len(accounts))
        if cancelled():
            return finish("interrupted", "interrupted")
        if len(yoto_connections) > 1:
            return connection_failed("yoto", "multiple_connections")
        if not accounts:
            return connection_failed("yoto")
        if not target.get("backup_id"):
            if not spotify or spotify[0]["status"] != "connected":
                return connection_failed("spotify")
            try:
                sp = get_spotify_client(
                    partial(self.credentials.access_token, spotify[0]["id"])
                )
            except AuthError:
                return connection_failed("spotify")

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
            diagnostics = {}
            step = "authorize_connection"
            try:
                if account["status"] != "connected":
                    raise AuthError("Reconnect required")
                with YotoClient(partial(self.credentials.access_token, ident)) as yoto:
                    step = "discover_cards"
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
                diagnostics = {"provider": "yoto", "step": step}
            except YotoAPIError as exc:
                problem = provider_error_code(exc.status_code, "source_incomplete")
                diagnostics = {
                    "provider": "yoto",
                    "step": step,
                    "http_status": exc.status_code,
                }
            except Exception:  # noqa: BLE001 - prevent provider exceptions escaping
                # Third party exceptions can include signed URLs or response bodies.
                problem = "internal_error"

            card_counts = Counter()
            for card in results:
                card_counts[card.outcome] += 1
                card_diagnostics = {
                    key: value
                    for key, value in (
                        ("provider", card.provider),
                        ("step", card.step),
                        ("http_status", card.http_status),
                    )
                    if value is not None
                }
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
                        **({"download": card.download} if card.download else {}),
                        **card_diagnostics,
                    },
                )
                complete = card.outcome in _SUCCEEDED or card.outcome == "unchanged"
                if not complete:
                    problem = card.error_code or "internal_error"
                reporter.emit(
                    "card_finished",
                    "error"
                    if card.outcome == "failed"
                    else ("info" if complete else "warning"),
                    account_id=ident,
                    card_id=card.card_id,
                    outcome=card.outcome,
                    error_code=card.error_code,
                    download=card.download or None,
                    plan=card.diff
                    if request.mode == "sync" and card.outcome != "unchanged"
                    else None,
                    **card_diagnostics,
                )
            if not results and target.get("card_id") and not problem:
                problem = "remote_changed"
            if problem:
                failures.append(problem)
            counts.update(card_counts)
            good = sum(card_counts[outcome] for outcome in _SUCCEEDED)
            applied = good + card_counts["partial"]
            completed += applied
            status = ("partial" if applied else "failed") if problem else "success"
            reason = problem or ("no_matches" if not results else None)
            self.db.record_account(
                request.id,
                ident,
                status,
                {"label": account["label"], "error_code": reason, **diagnostics},
            )
            reporter.emit(
                "account_finished",
                "warning" if problem else "info",
                account_id=ident,
                outcome=status,
                count=len(results),
                succeeded=good,
                unchanged=card_counts["unchanged"],
                reason=reason,
                **diagnostics,
            )
        if cancelled():
            return finish("interrupted", "interrupted")
        if failures:
            return finish("partial" if completed else "failed", failures[0])
        return finish("success", None if counts else "no_matches")
