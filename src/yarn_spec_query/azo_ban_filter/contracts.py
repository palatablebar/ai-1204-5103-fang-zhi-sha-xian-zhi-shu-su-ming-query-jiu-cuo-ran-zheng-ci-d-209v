"""Public data contracts for M4 azo dye compliance blocking and effective-window audits."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class ComplianceVerdict(str, Enum):
    """Final deterministic disposition for a dye compliance inspection."""

    PASS = "PASS"
    WARN = "WARN"
    QUARANTINE = "QUARANTINE"
    BLOCKED = "BLOCKED"


class WindowStatus(str, Enum):
    """Evaluation state of a rule's half-open [effective_from, effective_to) UTC window."""

    ACTIVE = "ACTIVE"
    NOT_YET_EFFECTIVE = "NOT_YET_EFFECTIVE"
    EXPIRED = "EXPIRED"
    INVALID_WINDOW = "INVALID_WINDOW"


@dataclass(frozen=True)
class RuleEvaluationHit:
    """Single rule match record including precedence metadata and UTC window classification."""

    rule_id: str
    dye_keyword: str
    chemical_family: str
    action: str
    priority: int
    severity_rank: int
    non_overridable: bool
    window_status: WindowStatus
    effective_from_utc: str
    effective_to_utc: str | None
    regulation_ref: str
    fastness_breached: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "dye_keyword": self.dye_keyword,
            "chemical_family": self.chemical_family,
            "action": self.action,
            "priority": self.priority,
            "severity_rank": self.severity_rank,
            "non_overridable": self.non_overridable,
            "window_status": self.window_status.value,
            "effective_from_utc": self.effective_from_utc,
            "effective_to_utc": self.effective_to_utc,
            "regulation_ref": self.regulation_ref,
            "fastness_breached": self.fastness_breached,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class AzoBlockTicket:
    """Deterministic compliance ticket documenting blocked azo terms and suppressed overrides."""

    ticket_id: str
    edition_id: str
    evaluated_at_utc: str
    verdict: ComplianceVerdict
    blocked: bool
    winning_rule_id: str | None
    blocked_terms: tuple[str, ...]
    active_hits: tuple[RuleEvaluationHit, ...]
    suppressed_hits: tuple[RuleEvaluationHit, ...]
    window_skipped_hits: tuple[RuleEvaluationHit, ...]
    fastness_violation: bool
    reported_fastness: float | None
    audit_notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "edition_id": self.edition_id,
            "evaluated_at_utc": self.evaluated_at_utc,
            "verdict": self.verdict.value,
            "blocked": self.blocked,
            "winning_rule_id": self.winning_rule_id,
            "blocked_terms": list(self.blocked_terms),
            "active_hits": [hit.to_dict() for hit in self.active_hits],
            "suppressed_hits": [hit.to_dict() for hit in self.suppressed_hits],
            "window_skipped_hits": [hit.to_dict() for hit in self.window_skipped_hits],
            "fastness_violation": self.fastness_violation,
            "reported_fastness": self.reported_fastness,
            "audit_notes": list(self.audit_notes),
        }
