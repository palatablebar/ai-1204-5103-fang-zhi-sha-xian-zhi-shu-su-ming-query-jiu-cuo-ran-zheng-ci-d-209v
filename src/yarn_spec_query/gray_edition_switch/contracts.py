"""Public data contracts for M6 gray edition routing and CAS switch control."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class SwitchOutcome(str, Enum):
    """Result status of an optimistic-lock edition switch attempt."""

    APPLIED = "APPLIED"
    CONFLICT_STALE_CAS = "CONFLICT_STALE_CAS"
    REJECTED_NO_GRAY = "REJECTED_NO_GRAY"
    REJECTED_NO_CANARY = "REJECTED_NO_CANARY"
    REJECTED_INVALID_PCT = "REJECTED_INVALID_PCT"
    REJECTED_UNKNOWN_EDITION = "REJECTED_UNKNOWN_EDITION"


class StaleEditionConflictError(RuntimeError):
    """Raised when an edition update supplies a stale CAS version (TRAP-26)."""

    def __init__(self, expected_cas: int, actual_cas: int, slot_name: str) -> None:
        self.expected_cas = expected_cas
        self.actual_cas = actual_cas
        self.slot_name = slot_name
        super().__init__(
            f"Stale CAS version for slot '{slot_name}': expected {expected_cas}, actual {actual_cas}"
        )


@dataclass(frozen=True)
class EditionRoutingState:
    """Current active stable/gray dictionary pointers and optimistic-lock version."""

    slot_name: str
    stable_edition_id: str
    gray_edition_id: str | None
    gray_traffic_pct: int
    cas_version: int
    updated_by: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot_name": self.slot_name,
            "stable_edition_id": self.stable_edition_id,
            "gray_edition_id": self.gray_edition_id,
            "gray_traffic_pct": self.gray_traffic_pct,
            "cas_version": self.cas_version,
            "updated_by": self.updated_by,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class RoutingDecision:
    """Deterministic traffic routing choice for a single procurement search query."""

    edition_id: str
    edition_slot: str
    hash_bucket: int
    gray_traffic_pct: int
    cas_version: int
    forced: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "edition_slot": self.edition_slot,
            "hash_bucket": self.hash_bucket,
            "gray_traffic_pct": self.gray_traffic_pct,
            "cas_version": self.cas_version,
            "forced": self.forced,
        }


@dataclass(frozen=True)
class SwitchReceipt:
    """Immutable audit receipt produced for every switch, promotion, or stale-CAS rejection."""

    switch_id: str
    applied: bool
    outcome: SwitchOutcome
    cas_version_before: int
    cas_version_after: int
    prev_stable_id: str | None
    next_stable_id: str | None
    prev_gray_id: str | None
    next_gray_id: str | None
    prev_gray_pct: int
    next_gray_pct: int
    operator: str
    reason: str
    switched_at: str
    cache_entries_invalidated: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "switch_id": self.switch_id,
            "applied": self.applied,
            "outcome": self.outcome.value,
            "cas_version_before": self.cas_version_before,
            "cas_version_after": self.cas_version_after,
            "prev_stable_id": self.prev_stable_id,
            "next_stable_id": self.next_stable_id,
            "prev_gray_id": self.prev_gray_id,
            "next_gray_id": self.next_gray_id,
            "prev_gray_pct": self.prev_gray_pct,
            "next_gray_pct": self.next_gray_pct,
            "operator": self.operator,
            "reason": self.reason,
            "switched_at": self.switched_at,
            "cache_entries_invalidated": self.cache_entries_invalidated,
        }
