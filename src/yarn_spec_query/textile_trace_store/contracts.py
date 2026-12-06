"""Public data contracts for M7 query rewrite ledger and atomic JSON report export."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class QueryTraceRecord:
    """Persisted audit record joining edition version, rewrite graph, azo ticket, and intent decision."""

    trace_id: str
    tenant_id: str
    raw_query: str
    edition_id: str
    edition_slot: str
    edition_digest: str
    count_spans: dict[str, Any]
    rewrite_graph: dict[str, Any]
    azo_ticket: dict[str, Any]
    intent_decision: dict[str, Any]
    degraded_flags: tuple[str, ...]
    record_sha256: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "tenant_id": self.tenant_id,
            "raw_query": self.raw_query,
            "edition_id": self.edition_id,
            "edition_slot": self.edition_slot,
            "edition_digest": self.edition_digest,
            "count_spans": self.count_spans,
            "rewrite_graph": self.rewrite_graph,
            "azo_ticket": self.azo_ticket,
            "intent_decision": self.intent_decision,
            "degraded_flags": list(self.degraded_flags),
            "record_sha256": self.record_sha256,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class LedgerSummary:
    """Aggregate distribution metrics computed across persisted query traces."""

    total_traces: int
    blocked_count: int
    quarantined_count: int
    abstained_count: int
    degraded_count: int
    edition_counts: dict[str, int] = field(default_factory=dict)
    verdict_counts: dict[str, int] = field(default_factory=dict)
    blocked_dye_terms: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_traces": self.total_traces,
            "blocked_count": self.blocked_count,
            "quarantined_count": self.quarantined_count,
            "abstained_count": self.abstained_count,
            "degraded_count": self.degraded_count,
            "edition_counts": dict(self.edition_counts),
            "verdict_counts": dict(self.verdict_counts),
            "blocked_dye_terms": dict(self.blocked_dye_terms),
        }


@dataclass(frozen=True)
class AtomicReportReceipt:
    """Receipt returned after atomically exporting a ledger JSON report."""

    report_path: str
    trace_count: int
    report_sha256: str
    exported_at: str
    integrity_verified: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "report_path": self.report_path,
            "trace_count": self.trace_count,
            "report_sha256": self.report_sha256,
            "exported_at": self.exported_at,
            "integrity_verified": self.integrity_verified,
        }
