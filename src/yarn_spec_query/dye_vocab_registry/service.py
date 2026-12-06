"""Service facade for M3 SQLite WAL dyeing dictionary registry and cache invalidation."""

from __future__ import annotations

import json
from typing import Any, Callable, TypeVar

from yarn_spec_query.core.dye_wal_db import DyeWalDatabase, canonical_json_sha256, utc_now_iso
from yarn_spec_query.dye_vocab_registry.contracts import CacheTelemetry, EditionSnapshot
from yarn_spec_query.dye_vocab_registry.snapshot_cache import DigestBoundSnapshotCache

T = TypeVar("T")


class DyeVocabRegistryService:
    """Loads active dye/fiber vocabulary snapshots from SQLite WAL with digest-verified caching."""

    def __init__(
        self,
        db: DyeWalDatabase,
        policy_cfg: dict[str, Any],
        policy_digest: str | None = None,
    ) -> None:
        self._db = db
        self._policy_cfg = dict(policy_cfg)
        self._policy_digest = policy_digest or canonical_json_sha256(self._policy_cfg)
        cache_cfg = self._policy_cfg.get("vocab_cache") or {}
        self._cache = DigestBoundSnapshotCache(
            db=db,
            max_expansion_entries=int(cache_cfg.get("max_entries", 256)),
            enforce_wal_data_version=bool(cache_cfg.get("enforce_wal_data_version", True)),
        )

    @property
    def policy_digest(self) -> str:
        return self._policy_digest

    def update_policy(self, new_policy_cfg: dict[str, Any]) -> str:
        """Update active policy config and recompute digest, forcing cache invalidation on drift."""
        new_digest = canonical_json_sha256(new_policy_cfg)
        self._policy_cfg = dict(new_policy_cfg)
        if new_digest != self._policy_digest:
            self._policy_digest = new_digest
            self._cache.invalidate_all("POLICY_UPDATED")
        return self._policy_digest

    def get_edition_snapshot(self, edition_id: str) -> EditionSnapshot:
        """Retrieve a consistent snapshot for edition_id bound to the current policy digest."""
        return self._cache.get_snapshot(edition_id, self._policy_digest)

    def get_active_stable_snapshot(self, slot_name: str = "default") -> EditionSnapshot:
        """Resolve the current stable edition pointer in SQLite WAL and load its snapshot."""
        with self._db.read_connection() as conn:
            row = conn.execute(
                "SELECT stable_edition_id FROM edition_routing_state WHERE slot_name = ?",
                (slot_name,),
            ).fetchone()
        if row is None:
            raise KeyError(f"Routing slot not initialized: {slot_name}")
        return self.get_edition_snapshot(str(row["stable_edition_id"]))

    def list_editions(self) -> list[dict[str, Any]]:
        """List all dictionary editions stored in SQLite WAL."""
        with self._db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT edition_id, edition_slot, revision_seq, status, temperature,
                       payload_sha256, created_at
                FROM dictionary_editions
                ORDER BY revision_seq ASC, edition_id ASC
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def upsert_vocab_alias(
        self,
        edition_id: str,
        term_id: str,
        alias: str,
        canonical_code: str,
        canonical_name: str,
        edit_cost: float = 0.2,
        default_ratio: float | None = None,
        category: str = "fiber",
    ) -> EditionSnapshot:
        """Mutate an edition's vocabulary in SQLite WAL, bump revision_seq/payload_sha256, and reload."""
        with self._db.immediate_transaction() as conn:
            ed_row = conn.execute(
                "SELECT revision_seq, temperature, metadata_json FROM dictionary_editions WHERE edition_id = ?",
                (edition_id,),
            ).fetchone()
            if ed_row is None:
                raise KeyError(f"Unknown dictionary edition: {edition_id}")

            conn.execute(
                """
                INSERT INTO fiber_vocab_terms (
                    edition_id, term_id, alias, canonical_code, canonical_name,
                    edit_cost, default_ratio, category
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(edition_id, alias) DO UPDATE SET
                    term_id = excluded.term_id,
                    canonical_code = excluded.canonical_code,
                    canonical_name = excluded.canonical_name,
                    edit_cost = excluded.edit_cost,
                    default_ratio = excluded.default_ratio,
                    category = excluded.category
                """,
                (
                    edition_id,
                    term_id,
                    alias,
                    canonical_code,
                    canonical_name,
                    float(edit_cost),
                    default_ratio,
                    category,
                ),
            )
            vocab_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT term_id, alias, canonical_code, canonical_name, edit_cost, default_ratio, category "
                    "FROM fiber_vocab_terms WHERE edition_id = ? ORDER BY alias ASC",
                    (edition_id,),
                ).fetchall()
            ]
            rule_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT rule_id, dye_keyword, chemical_family, action, priority, non_overridable, "
                    "min_fastness, effective_from, effective_to, regulation_ref "
                    "FROM dye_compliance_rules WHERE edition_id = ? ORDER BY rule_id ASC",
                    (edition_id,),
                ).fetchall()
            ]
            new_revision = int(ed_row["revision_seq"]) + 1
            new_digest = canonical_json_sha256(
                {
                    "edition_id": edition_id,
                    "temperature": float(ed_row["temperature"]),
                    "vocab_terms": vocab_rows,
                    "compliance_rules": rule_rows,
                }
            )
            conn.execute(
                """
                UPDATE dictionary_editions
                SET revision_seq = ?, payload_sha256 = ?, metadata_json = ?
                WHERE edition_id = ?
                """,
                (
                    new_revision,
                    new_digest,
                    json.dumps({"last_mutated_at": utc_now_iso()}, ensure_ascii=False, sort_keys=True),
                    edition_id,
                ),
            )
        return self.get_edition_snapshot(edition_id)

    def cached_expansion(
        self,
        snapshot: EditionSnapshot,
        cache_token: str,
        compute_fn: Callable[[], T],
    ) -> tuple[T, bool]:
        """Execute or retrieve a cached expansion bound to the snapshot composite digest."""
        return self._cache.get_or_compute_expansion(snapshot, cache_token, compute_fn)

    def invalidate_cache(self, reason: str = "EDITION_SWITCHED") -> int:
        """Explicitly invalidate cached snapshots and expansions (called on edition switches)."""
        return self._cache.invalidate_all(reason)

    def telemetry(self) -> CacheTelemetry:
        return self._cache.telemetry()
