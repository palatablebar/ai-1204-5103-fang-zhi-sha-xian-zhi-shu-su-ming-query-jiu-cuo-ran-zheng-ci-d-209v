"""Service facade for M7 persistent query rewrite ledger and atomic JSON report export."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from yarn_spec_query.azo_ban_filter.contracts import AzoBlockTicket
from yarn_spec_query.blend_intent_scorer.contracts import IntentDecision
from yarn_spec_query.core.dye_wal_db import DyeWalDatabase
from yarn_spec_query.count_parser.contracts import CountParseResult
from yarn_spec_query.dye_vocab_registry.contracts import EditionSnapshot
from yarn_spec_query.fiber_blend_canon.contracts import BlendRewriteGraph
from yarn_spec_query.gray_edition_switch.contracts import RoutingDecision
from yarn_spec_query.textile_trace_store.contracts import (
    AtomicReportReceipt,
    LedgerSummary,
    QueryTraceRecord,
)
from yarn_spec_query.textile_trace_store.ledger_exporter import TextileLedgerEngine


class TextileTraceStoreService:
    """Persists complete query rewrite pipelines into SQLite WAL and exports atomic JSON reports."""

    def __init__(self, db: DyeWalDatabase) -> None:
        self._engine = TextileLedgerEngine(db)

    def record_pipeline_trace(
        self,
        tenant_id: str,
        count_result: CountParseResult,
        rewrite_graph: BlendRewriteGraph,
        azo_ticket: AzoBlockTicket,
        intent_decision: IntentDecision,
        snapshot: EditionSnapshot,
        routing: RoutingDecision,
        trace_id: str | None = None,
    ) -> QueryTraceRecord:
        """Persist one end-to-end query rewrite and compliance evidence row."""
        degraded: list[str] = list(count_result.anomalies)
        degraded.extend(rewrite_graph.degraded_flags)
        if azo_ticket.fastness_violation:
            degraded.append("COLORFASTNESS_BELOW_THRESHOLD")
        if azo_ticket.blocked:
            degraded.append("AZO_DYE_HARD_BLOCKED")
        if intent_decision.abstained:
            degraded.append(f"INTENT_ABSTAINED:{intent_decision.verdict.value}")

        return self._engine.append_record(
            tenant_id=tenant_id,
            raw_query=count_result.raw_query,
            edition_id=snapshot.edition_id,
            edition_slot=routing.edition_slot,
            edition_digest=snapshot.composite_digest,
            count_spans=count_result.to_dict(),
            rewrite_graph=rewrite_graph.to_dict(),
            azo_ticket=azo_ticket.to_dict(),
            intent_decision=intent_decision.to_dict(),
            degraded_flags=degraded,
            trace_id=trace_id,
        )

    def get_trace(self, trace_id: str) -> QueryTraceRecord | None:
        return self._engine.fetch_by_id(trace_id)

    def list_traces(
        self,
        limit: int = 50,
        edition_id: str | None = None,
        tenant_id: str | None = None,
    ) -> list[QueryTraceRecord]:
        return self._engine.fetch_recent(limit=limit, edition_id=edition_id, tenant_id=tenant_id)

    def verify_trace(self, trace_id: str) -> bool:
        record = self._engine.fetch_by_id(trace_id)
        if record is None:
            return False
        return self._engine.verify_integrity(record)

    def summarize(self, limit: int = 200, edition_id: str | None = None) -> LedgerSummary:
        records = self._engine.fetch_recent(limit=limit, edition_id=edition_id)
        return self._engine.build_summary(records)

    def export_report(
        self,
        output_path: str | Path,
        limit: int = 100,
        edition_id: str | None = None,
    ) -> AtomicReportReceipt:
        return self._engine.write_atomic_report(
            output_path=output_path,
            limit=limit,
            edition_id=edition_id,
        )

    def to_compact_audit_view(self, record: QueryTraceRecord) -> dict[str, Any]:
        best = record.rewrite_graph.get("best_candidate") or {}
        return {
            "trace_id": record.trace_id,
            "tenant_id": record.tenant_id,
            "edition_id": record.edition_id,
            "edition_slot": record.edition_slot,
            "canonical_query": best.get("canonical_query", ""),
            "blend_formula": best.get("blend_formula", "UNSPECIFIED"),
            "azo_verdict": record.azo_ticket.get("verdict"),
            "intent_verdict": record.intent_decision.get("verdict"),
            "degraded_flags": list(record.degraded_flags),
            "record_sha256": record.record_sha256,
        }
