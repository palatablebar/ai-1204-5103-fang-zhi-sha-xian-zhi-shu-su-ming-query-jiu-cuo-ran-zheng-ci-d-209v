"""SQLite WAL persistence engine, policy loader, and atomic JSON exporter."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS dictionary_editions (
    edition_id TEXT PRIMARY KEY,
    edition_slot TEXT NOT NULL,
    revision_seq INTEGER NOT NULL,
    status TEXT NOT NULL,
    temperature REAL NOT NULL,
    metadata_json TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fiber_vocab_terms (
    edition_id TEXT NOT NULL,
    term_id TEXT NOT NULL,
    alias TEXT NOT NULL,
    canonical_code TEXT NOT NULL,
    canonical_name TEXT NOT NULL,
    edit_cost REAL NOT NULL,
    default_ratio REAL,
    category TEXT NOT NULL,
    PRIMARY KEY (edition_id, alias),
    FOREIGN KEY (edition_id) REFERENCES dictionary_editions(edition_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS dye_compliance_rules (
    edition_id TEXT NOT NULL,
    rule_id TEXT NOT NULL,
    dye_keyword TEXT NOT NULL,
    chemical_family TEXT NOT NULL,
    action TEXT NOT NULL,
    priority INTEGER NOT NULL,
    non_overridable INTEGER NOT NULL,
    min_fastness REAL,
    effective_from TEXT NOT NULL,
    effective_to TEXT,
    regulation_ref TEXT NOT NULL,
    PRIMARY KEY (edition_id, rule_id),
    FOREIGN KEY (edition_id) REFERENCES dictionary_editions(edition_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS edition_routing_state (
    slot_name TEXT PRIMARY KEY,
    stable_edition_id TEXT NOT NULL,
    gray_edition_id TEXT,
    gray_traffic_pct INTEGER NOT NULL,
    cas_version INTEGER NOT NULL,
    updated_by TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS edition_switch_audit (
    switch_id TEXT PRIMARY KEY,
    prev_stable_id TEXT,
    next_stable_id TEXT,
    prev_gray_id TEXT,
    next_gray_id TEXT,
    prev_gray_pct INTEGER NOT NULL,
    next_gray_pct INTEGER NOT NULL,
    cas_version_before INTEGER NOT NULL,
    cas_version_after INTEGER NOT NULL,
    operator TEXT NOT NULL,
    reason TEXT NOT NULL,
    outcome TEXT NOT NULL,
    switched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS query_trace_ledger (
    trace_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    raw_query TEXT NOT NULL,
    edition_id TEXT NOT NULL,
    edition_slot TEXT NOT NULL,
    edition_digest TEXT NOT NULL,
    count_spans_json TEXT NOT NULL,
    rewrite_graph_json TEXT NOT NULL,
    azo_ticket_json TEXT NOT NULL,
    intent_decision_json TEXT NOT NULL,
    degraded_flags_json TEXT NOT NULL,
    record_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_trace_edition ON query_trace_ledger(edition_id, created_at);
CREATE INDEX IF NOT EXISTS idx_trace_tenant ON query_trace_ledger(tenant_id, created_at);
"""


def utc_now_iso() -> str:
    """Return current timezone-aware UTC ISO-8601 timestamp."""
    return datetime.now(timezone.utc).isoformat()


def canonical_json_sha256(payload: Any) -> str:
    """Compute a deterministic SHA-256 hex digest for JSON-serializable payloads."""
    serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def load_policy_bundle(policy_path: str | Path) -> tuple[dict[str, Any], str]:
    """Load policy JSON file and return (policy_dict, sha256_digest)."""
    path = Path(policy_path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Policy file must contain a JSON object: {path}")
    return raw, canonical_json_sha256(raw)


def atomic_write_json(target_path: str | Path, payload: Any) -> Path:
    """Write JSON atomically via same-directory tempfile + fsync + os.replace."""
    dest = Path(target_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp_path), str(dest))
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return dest


class DyeWalDatabase:
    """SQLite WAL database wrapper supporting immediate CAS transactions and data_version probes."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def initialize_schema(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(SCHEMA_DDL)
        finally:
            conn.close()

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def immediate_transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def wal_mode_status(self) -> dict[str, Any]:
        with self.read_connection() as conn:
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            data_version = conn.execute("PRAGMA data_version").fetchone()[0]
            page_count = conn.execute("PRAGMA page_count").fetchone()[0]
        return {
            "db_path": str(self.db_path),
            "journal_mode": str(journal_mode),
            "data_version": int(data_version),
            "page_count": int(page_count),
        }


def seed_editions_from_payload(db: DyeWalDatabase, seed_payload: dict[str, Any]) -> dict[str, Any]:
    """Idempotently populate dictionary editions, vocab terms, compliance rules, and initial routing."""
    editions = seed_payload.get("editions") or []
    initial_routing = seed_payload.get("initial_routing") or {}
    inserted_editions: list[str] = []

    with db.immediate_transaction() as conn:
        for edition in editions:
            edition_id = str(edition["edition_id"])
            vocab_terms = list(edition.get("vocab_terms") or [])
            compliance_rules = list(edition.get("compliance_rules") or [])
            payload_digest = canonical_json_sha256(
                {
                    "edition_id": edition_id,
                    "temperature": float(edition.get("temperature", 1.35)),
                    "vocab_terms": vocab_terms,
                    "compliance_rules": compliance_rules,
                }
            )
            conn.execute(
                """
                INSERT INTO dictionary_editions (
                    edition_id, edition_slot, revision_seq, status, temperature,
                    metadata_json, payload_sha256, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(edition_id) DO UPDATE SET
                    edition_slot = excluded.edition_slot,
                    revision_seq = excluded.revision_seq,
                    status = excluded.status,
                    temperature = excluded.temperature,
                    metadata_json = excluded.metadata_json,
                    payload_sha256 = excluded.payload_sha256
                """,
                (
                    edition_id,
                    str(edition.get("edition_slot", "stable")),
                    int(edition.get("revision_seq", 1)),
                    str(edition.get("status", "ACTIVE")),
                    float(edition.get("temperature", 1.35)),
                    json.dumps(edition.get("metadata") or {}, ensure_ascii=False, sort_keys=True),
                    payload_digest,
                    utc_now_iso(),
                ),
            )
            conn.execute("DELETE FROM fiber_vocab_terms WHERE edition_id = ?", (edition_id,))
            for term in vocab_terms:
                conn.execute(
                    """
                    INSERT INTO fiber_vocab_terms (
                        edition_id, term_id, alias, canonical_code, canonical_name,
                        edit_cost, default_ratio, category
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        edition_id,
                        str(term["term_id"]),
                        str(term["alias"]),
                        str(term["canonical_code"]),
                        str(term["canonical_name"]),
                        float(term.get("edit_cost", 0.2)),
                        None if term.get("default_ratio") is None else float(term["default_ratio"]),
                        str(term.get("category", "fiber")),
                    ),
                )
            conn.execute("DELETE FROM dye_compliance_rules WHERE edition_id = ?", (edition_id,))
            for rule in compliance_rules:
                conn.execute(
                    """
                    INSERT INTO dye_compliance_rules (
                        edition_id, rule_id, dye_keyword, chemical_family, action,
                        priority, non_overridable, min_fastness, effective_from,
                        effective_to, regulation_ref
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        edition_id,
                        str(rule["rule_id"]),
                        str(rule["dye_keyword"]),
                        str(rule["chemical_family"]),
                        str(rule["action"]),
                        int(rule["priority"]),
                        1 if rule.get("non_overridable") else 0,
                        None if rule.get("min_fastness") is None else float(rule["min_fastness"]),
                        str(rule["effective_from"]),
                        None if rule.get("effective_to") is None else str(rule["effective_to"]),
                        str(rule.get("regulation_ref", "GB 18401")),
                    ),
                )
            inserted_editions.append(edition_id)

        if initial_routing:
            slot_name = str(initial_routing.get("slot_name", "default"))
            existing = conn.execute(
                "SELECT slot_name FROM edition_routing_state WHERE slot_name = ?",
                (slot_name,),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO edition_routing_state (
                        slot_name, stable_edition_id, gray_edition_id,
                        gray_traffic_pct, cas_version, updated_by, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        slot_name,
                        str(initial_routing["stable_edition_id"]),
                        initial_routing.get("gray_edition_id"),
                        int(initial_routing.get("gray_traffic_pct", 0)),
                        1,
                        str(initial_routing.get("operator", "bootstrap")),
                        utc_now_iso(),
                    ),
                )

    return {"seeded_editions": inserted_editions}
