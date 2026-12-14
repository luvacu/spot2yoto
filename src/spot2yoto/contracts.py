"""Records shared by HTTP handlers, worker and synchronous sync engine."""

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RunRequest:
    id: str
    trigger: str
    mode: str
    target: dict[str, Any] | None
    requested_at: int
    review_id: str | None = None


@dataclass(frozen=True)
class CardResult:
    account_id: str
    card_id: str
    title: str
    outcome: str
    error_code: str | None = None
    counts: dict[str, int] = field(default_factory=dict)
    diff: dict[str, Any] = field(default_factory=dict)
    provider: str | None = None
    step: str | None = None
    http_status: int | None = None
    download: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RunResult:
    status: str
    reason: str | None = None
    counts: dict[str, int] = field(default_factory=dict)
