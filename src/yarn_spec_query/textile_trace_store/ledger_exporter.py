"""SQLite WAL ledger persistence, integrity verifier, and atomic JSON report writer."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from yarn_spec_query.core.dye_wal_db import (
    DyeWalDatabase,
    atomic_write_json,
    canonical_json_sha256,
    utc_now_iso,
)
from yarn_spec_query.textile_trace_store.contracts import (
    AtomicReportReceipt,
    LedgerSummary,
    QueryTraceRecord,
)


def compute_trace_checksum(
    trace_id: str,
    tenant_id: str,
    raw_query: str,
    edition_id: str,
    edition_slot: str,
    edition_digest: str,
    count_spans: dict[str, Any],
    rewrite_graph: dict[str, Any],
    azo_ticket: dict[str, Any],
    intent_decision: dict[str, Any],
    degraded_flags: list[str] | tuple[str, ...],
) -> str:
    """Compute a tamper-evident SHA-256 digest over a trace payload."""
    body = {
        "trace_id": trace_id,
        "tenant_id": tenant_id,
        "raw_query": raw_query,
        "edition_id": edition_id,
        "edition_slot": edition_slot,
        "edition_digest": edition_digest,
        "count_spans": count_spans,
        "rewrite_graph": rewrite_graph,
        "azo_ticket": azo_ticket,
        "intent_decision": intent_decision,
        "degraded_flags": list(degraded_flags),
    }
    return canonical_json_sha256(body)


class TextileLedgerEngine:
    """Manages durable WAL storage, checksum verification, and atomic JSON exports."""

    def __init__(self, db: DyeWalDatabase) -> None:
        self._db = db

    def append_record(
        self,
        tenant_id: str,
        raw_query: str,
        edition_id: str,
        edition_slot: str,
        edition_digest: str,
        count_spans: dict[str, Any],
        rewrite_graph: dict[str, Any],
        azo_ticket: dict[str, Any],
        intent_decision: dict[str, Any],
        degraded_flags: list[str],
        trace_id: str | None = None,
    ) -> QueryTraceRecord:
        tid = trace_id or f"TR-{uuid.uuid4().hex[:14].upper()}"
        created_at = utc_now_iso()
        dedup_flags = tuple(dict.fromkeys(degraded_flags))
        digest = compute_trace_checksum(
            trace_id=tid,
            tenant_id=tenant_id,
            raw_query=raw_query,
            edition_id=edition_id,
            edition_slot=edition_slot,
            edition_digest=edition_digest,
            count_spans=count_spans,
            rewrite_graph=rewrite_graph,
            azo_ticket=azo_ticket,
            intent_decision=intent_decision,
            degraded_flags=dedup_flags,
        )

        with self._db.immediate_transaction() as conn:
            conn.execute(
                """
                INSERT INTO query_trace_ledger (
                    trace_id, tenant_id, raw_query, edition_id, edition_slot, edition_digest,
                    count_spans_json, rewrite_graph_json, azo_ticket_json,
                    intent_decision_json, degraded_flags_json, record_sha256, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tid,
                    tenant_id,
                    raw_query,
                    edition_id,
                    edition_slot,
                    edition_digest,
                    json.dumps(count_spans, ensure_ascii=False, sort_keys=True),
                    json.dumps(rewrite_graph, ensure_ascii=False, sort_keys=True),
                    json.dumps(azo_ticket, ensure_ascii=False, sort_keys=True),
                    json.dumps(intent_decision, ensure_ascii=False, sort_keys=True),
                    json.dumps(list(dedup_flags), ensure_ascii=False),
                    digest,
                    created_at,
                ),
            )

        return QueryTraceRecord(
            trace_id=tid,
            tenant_id=tenant_id,
            raw_query=raw_query,
            edition_id=edition_id,
            edition_slot=edition_slot,
            edition_digest=edition_digest,
            count_spans=count_spans,
            rewrite_graph=rewrite_graph,
            azo_ticket=azo_ticket,
            intent_decision=intent_decision,
            degraded_flags=dedup_flags,
            record_sha256=digest,
            created_at=created_at,
        )

    def _row_to_record(self, row: Any) -> QueryTraceRecord:
        return QueryTraceRecord(
            trace_id=str(row["trace_id"]),
            tenant_id=str(row["tenant_id"]),
            raw_query=str(row["raw_query"]),
            edition_id=str(row["edition_id"]),
            edition_slot=str(row["edition_slot"]),
            edition_digest=str(row["edition_digest"]),
            count_spans=json.loads(str(row["count_spans_json"])),
            rewrite_graph=json.loads(str(row["rewrite_graph_json"])),
            azo_ticket=json.loads(str(row["azo_ticket_json"])),
            intent_decision=json.loads(str(row["intent_decision_json"])),
            degraded_flags=tuple(json.loads(str(row["degraded_flags_json"]))),
            record_sha256=str(row["record_sha256"]),
            created_at=str(row["created_at"]),
        )

    def fetch_by_id(self, trace_id: str) -> QueryTraceRecord | None:
        with self._db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM query_trace_ledger WHERE trace_id = ?",
                (trace_id,),
            ).fetchone()
        return None if row is None else self._row_to_record(row)

    def fetch_recent(
        self,
        limit: int = 50,
        edition_id: str | None = None,
        tenant_id: str | None = None,
    ) -> list[QueryTraceRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if edition_id is not None:
            clauses.append("edition_id = ?")
            params.append(edition_id)
        if tenant_id is not None:
            clauses.append("tenant_id = ?")
            params.append(tenant_id)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        with self._db.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM query_trace_ledger {where_sql} ORDER BY rowid DESC LIMIT ?",
                tuple(params),
            ).fetchall()
        return [self._row_to_record(row) for row in rows]

    def verify_integrity(self, record: QueryTraceRecord) -> bool:
        expected = compute_trace_checksum(
            trace_id=record.trace_id,
            tenant_id=record.tenant_id,
            raw_query=record.raw_query,
            edition_id=record.edition_id,
            edition_slot=record.edition_slot,
            edition_digest=record.edition_digest,
            count_spans=record.count_spans,
            rewrite_graph=record.rewrite_graph,
            azo_ticket=record.azo_ticket,
            intent_decision=record.intent_decision,
            degraded_flags=record.degraded_flags,
        )
        return expected == record.record_sha256

    def build_summary(self, records: list[QueryTraceRecord]) -> LedgerSummary:
        blocked = 0
        quarantined = 0
        abstained = 0
        degraded = 0
        edition_counts: dict[str, int] = {}
        verdict_counts: dict[str, int] = {}
        blocked_terms: dict[str, int] = {}

        for rec in records:
            edition_counts[rec.edition_id] = edition_counts.get(rec.edition_id, 0) + 1
            verdict = str(rec.azo_ticket.get("verdict", "PASS"))
            verdict_counts[verdict] = verdict_counts.get(verdict, 0) + 1
            if verdict == "BLOCKED":
                blocked += 1
            elif verdict == "QUARANTINE":
                quarantined += 1
            if bool(rec.intent_decision.get("abstained", False)):
                abstained += 1
            if rec.degraded_flags:
                degraded += 1
            for term in rec.azo_ticket.get("blocked_terms") or []:
                blocked_terms[str(term)] = blocked_terms.get(str(term), 0) + 1

        return LedgerSummary(
            total_traces=len(records),
            blocked_count=blocked,
            quarantined_count=quarantined,
            abstained_count=abstained,
            degraded_count=degraded,
            edition_counts=edition_counts,
            verdict_counts=verdict_counts,
            blocked_dye_terms=blocked_terms,
        )

    def write_atomic_report(
        self,
        output_path: str | Path,
        limit: int = 100,
        edition_id: str | None = None,
    ) -> AtomicReportReceipt:
        records = self.fetch_recent(limit=limit, edition_id=edition_id)
        summary = self.build_summary(records)
        all_valid = all(self.verify_integrity(rec) for rec in records)
        exported_at = utc_now_iso()
        report_payload = {
            "report_schema": "yarn_spec_trace_report.v1",
            "exported_at": exported_at,
            "integrity_verified": all_valid,
            "summary": summary.to_dict(),
            "traces": [rec.to_dict() for rec in records],
        }
        report_sha = canonical_json_sha256(report_payload)
        report_payload["report_sha256"] = report_sha
        written_path = atomic_write_json(output_path, report_payload)
        return AtomicReportReceipt(
            report_path=str(written_path),
            trace_count=len(records),
            report_sha256=report_sha,
            exported_at=exported_at,
            integrity_verified=all_valid,
        )
