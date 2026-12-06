"""Public data contracts for M3 dye vocabulary snapshots and cache telemetry."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class VocabEntry:
    """Single colloquial-to-canonical fiber or dye-process dictionary record."""

    term_id: str
    alias: str
    canonical_code: str
    canonical_name: str
    edit_cost: float
    default_ratio: float | None
    category: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "term_id": self.term_id,
            "alias": self.alias,
            "canonical_code": self.canonical_code,
            "canonical_name": self.canonical_name,
            "edit_cost": round(self.edit_cost, 4),
            "default_ratio": self.default_ratio,
            "category": self.category,
        }


@dataclass(frozen=True)
class DyeComplianceRule:
    """Regulatory dye restriction or colorfastness rule inside an edition snapshot."""

    rule_id: str
    dye_keyword: str
    chemical_family: str
    action: str
    priority: int
    non_overridable: bool
    min_fastness: float | None
    effective_from: str
    effective_to: str | None
    regulation_ref: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "dye_keyword": self.dye_keyword,
            "chemical_family": self.chemical_family,
            "action": self.action,
            "priority": self.priority,
            "non_overridable": self.non_overridable,
            "min_fastness": self.min_fastness,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "regulation_ref": self.regulation_ref,
        }


@dataclass(frozen=True)
class EditionSnapshot:
    """Immutable point-in-time dictionary snapshot bound to DB payload and policy digests."""

    edition_id: str
    edition_slot: str
    revision_seq: int
    status: str
    temperature: float
    payload_sha256: str
    policy_digest: str
    composite_digest: str
    vocab_terms: tuple[VocabEntry, ...]
    compliance_rules: tuple[DyeComplianceRule, ...]
    loaded_at: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def lookup_alias(self, alias: str) -> list[VocabEntry]:
        """Return matching vocabulary entries by case-insensitive exact alias."""
        needle = alias.strip().lower()
        return [entry for entry in self.vocab_terms if entry.alias.strip().lower() == needle]

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "edition_slot": self.edition_slot,
            "revision_seq": self.revision_seq,
            "status": self.status,
            "temperature": self.temperature,
            "payload_sha256": self.payload_sha256,
            "policy_digest": self.policy_digest,
            "composite_digest": self.composite_digest,
            "vocab_count": len(self.vocab_terms),
            "rule_count": len(self.compliance_rules),
            "loaded_at": self.loaded_at,
        }


@dataclass(frozen=True)
class CacheTelemetry:
    """Observability counters for snapshot and expansion cache invalidation."""

    snapshot_hits: int
    snapshot_misses: int
    expansion_hits: int
    expansion_misses: int
    invalidations: int
    last_invalidation_reason: str
    cached_editions: tuple[str, ...]
    last_wal_data_version: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot_hits": self.snapshot_hits,
            "snapshot_misses": self.snapshot_misses,
            "expansion_hits": self.expansion_hits,
            "expansion_misses": self.expansion_misses,
            "invalidations": self.invalidations,
            "last_invalidation_reason": self.last_invalidation_reason,
            "cached_editions": list(self.cached_editions),
            "last_wal_data_version": self.last_wal_data_version,
        }
