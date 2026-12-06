"""WAL-aware dictionary snapshot loader and composite-digest cache controller (TRAP-54)."""

from __future__ import annotations

import hashlib
import json
import threading
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Callable, TypeVar

from yarn_spec_query.core.dye_wal_db import DyeWalDatabase
from yarn_spec_query.dye_vocab_registry.contracts import (
    CacheTelemetry,
    DyeComplianceRule,
    EditionSnapshot,
    VocabEntry,
)

T = TypeVar("T")


def build_composite_digest(
    edition_id: str,
    revision_seq: int,
    payload_sha256: str,
    policy_digest: str,
) -> str:
    """Compute cache invalidation fingerprint combining DB revision, payload hash, and policy hash."""
    raw = f"{edition_id}|{revision_seq}|{payload_sha256}|{policy_digest}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class DigestBoundSnapshotCache:
    """Thread-safe snapshot and expansion cache invalidated by WAL version and policy digest (TRAP-54)."""

    def __init__(
        self,
        db: DyeWalDatabase,
        max_expansion_entries: int = 256,
        enforce_wal_data_version: bool = True,
    ) -> None:
        self._db = db
        self._max_expansion_entries = max(16, int(max_expansion_entries))
        self._enforce_wal_data_version = bool(enforce_wal_data_version)
        self._lock = threading.RLock()
        self._snapshots: dict[str, EditionSnapshot] = {}
        self._expansions: OrderedDict[tuple[str, str, str], Any] = OrderedDict()
        self._snapshot_hits = 0
        self._snapshot_misses = 0
        self._expansion_hits = 0
        self._expansion_misses = 0
        self._invalidations = 0
        self._last_invalidation_reason = "NONE"
        self._last_wal_data_version = 0

    def _probe_edition_header(self, edition_id: str) -> tuple[dict[str, Any], int]:
        with self._db.read_connection() as conn:
            data_version = int(conn.execute("PRAGMA data_version").fetchone()[0])
            row = conn.execute(
                """
                SELECT edition_id, edition_slot, revision_seq, status, temperature,
                       metadata_json, payload_sha256
                FROM dictionary_editions
                WHERE edition_id = ?
                """,
                (edition_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"Unknown dictionary edition: {edition_id}")
        return dict(row), data_version

    def _load_full_snapshot(
        self,
        header: dict[str, Any],
        policy_digest: str,
        composite_digest: str,
    ) -> EditionSnapshot:
        edition_id = str(header["edition_id"])
        with self._db.read_connection() as conn:
            vocab_rows = conn.execute(
                """
                SELECT term_id, alias, canonical_code, canonical_name,
                       edit_cost, default_ratio, category
                FROM fiber_vocab_terms
                WHERE edition_id = ?
                ORDER BY length(alias) DESC, alias ASC
                """,
                (edition_id,),
            ).fetchall()
            rule_rows = conn.execute(
                """
                SELECT rule_id, dye_keyword, chemical_family, action, priority,
                       non_overridable, min_fastness, effective_from, effective_to, regulation_ref
                FROM dye_compliance_rules
                WHERE edition_id = ?
                ORDER BY priority DESC, rule_id ASC
                """,
                (edition_id,),
            ).fetchall()

        vocab_entries = tuple(
            VocabEntry(
                term_id=str(row["term_id"]),
                alias=str(row["alias"]),
                canonical_code=str(row["canonical_code"]),
                canonical_name=str(row["canonical_name"]),
                edit_cost=float(row["edit_cost"]),
                default_ratio=None if row["default_ratio"] is None else float(row["default_ratio"]),
                category=str(row["category"]),
            )
            for row in vocab_rows
        )
        rules = tuple(
            DyeComplianceRule(
                rule_id=str(row["rule_id"]),
                dye_keyword=str(row["dye_keyword"]),
                chemical_family=str(row["chemical_family"]),
                action=str(row["action"]),
                priority=int(row["priority"]),
                non_overridable=bool(row["non_overridable"]),
                min_fastness=None if row["min_fastness"] is None else float(row["min_fastness"]),
                effective_from=str(row["effective_from"]),
                effective_to=None if row["effective_to"] is None else str(row["effective_to"]),
                regulation_ref=str(row["regulation_ref"]),
            )
            for row in rule_rows
        )
        metadata = json.loads(str(header["metadata_json"])) if header.get("metadata_json") else {}
        return EditionSnapshot(
            edition_id=edition_id,
            edition_slot=str(header["edition_slot"]),
            revision_seq=int(header["revision_seq"]),
            status=str(header["status"]),
            temperature=float(header["temperature"]),
            payload_sha256=str(header["payload_sha256"]),
            policy_digest=policy_digest,
            composite_digest=composite_digest,
            vocab_terms=vocab_entries,
            compliance_rules=rules,
            loaded_at=datetime.now(timezone.utc).isoformat(),
            metadata=metadata,
        )

    def _evict_edition_expansions(self, edition_id: str) -> None:
        stale_keys = [key for key in self._expansions if key[0] == edition_id]
        for key in stale_keys:
            self._expansions.pop(key, None)

    def get_snapshot(self, edition_id: str, policy_digest: str) -> EditionSnapshot:
        """Fetch an EditionSnapshot, automatically invalidating on WAL or policy digest drift (TRAP-54)."""
        with self._lock:
            header, wal_data_version = self._probe_edition_header(edition_id)
            expected_digest = build_composite_digest(
                edition_id=edition_id,
                revision_seq=int(header["revision_seq"]),
                payload_sha256=str(header["payload_sha256"]),
                policy_digest=policy_digest,
            )
            cached = self._snapshots.get(edition_id)
            wal_changed = (
                self._enforce_wal_data_version
                and self._last_wal_data_version != 0
                and wal_data_version != self._last_wal_data_version
            )
            self._last_wal_data_version = wal_data_version

            if cached is not None and cached.composite_digest == expected_digest and not wal_changed:
                self._snapshot_hits += 1
                return cached

            if cached is not None:
                if cached.policy_digest != policy_digest:
                    reason = "POLICY_DIGEST_CHANGED"
                elif cached.payload_sha256 != str(header["payload_sha256"]) or cached.revision_seq != int(header["revision_seq"]):
                    reason = "EDITION_PAYLOAD_CHANGED"
                elif wal_changed:
                    reason = "WAL_DATA_VERSION_CHANGED"
                else:
                    reason = "COMPOSITE_DIGEST_MISMATCH"
                self._invalidations += 1
                self._last_invalidation_reason = reason
                self._evict_edition_expansions(edition_id)

            self._snapshot_misses += 1
            snapshot = self._load_full_snapshot(header, policy_digest, expected_digest)
            self._snapshots[edition_id] = snapshot
            return snapshot

    def get_or_compute_expansion(
        self,
        snapshot: EditionSnapshot,
        cache_token: str,
        compute_fn: Callable[[], T],
    ) -> tuple[T, bool]:
        """Lookup or populate an expansion result scoped strictly to (edition_id, composite_digest, token)."""
        cache_key = (snapshot.edition_id, snapshot.composite_digest, cache_token)
        with self._lock:
            if cache_key in self._expansions:
                self._expansion_hits += 1
                self._expansions.move_to_end(cache_key)
                return self._expansions[cache_key], True
            self._expansion_misses += 1
            value = compute_fn()
            self._expansions[cache_key] = value
            while len(self._expansions) > self._max_expansion_entries:
                self._expansions.popitem(last=False)
            return value, False

    def invalidate_all(self, reason: str = "EXPLICIT_INVALIDATION") -> int:
        """Invalidate all cached edition snapshots and derived query expansions."""
        with self._lock:
            evicted = len(self._snapshots) + len(self._expansions)
            self._snapshots.clear()
            self._expansions.clear()
            self._invalidations += 1
            self._last_invalidation_reason = reason
            return evicted

    def telemetry(self) -> CacheTelemetry:
        with self._lock:
            return CacheTelemetry(
                snapshot_hits=self._snapshot_hits,
                snapshot_misses=self._snapshot_misses,
                expansion_hits=self._expansion_hits,
                expansion_misses=self._expansion_misses,
                invalidations=self._invalidations,
                last_invalidation_reason=self._last_invalidation_reason,
                cached_editions=tuple(sorted(self._snapshots.keys())),
                last_wal_data_version=self._last_wal_data_version,
            )
