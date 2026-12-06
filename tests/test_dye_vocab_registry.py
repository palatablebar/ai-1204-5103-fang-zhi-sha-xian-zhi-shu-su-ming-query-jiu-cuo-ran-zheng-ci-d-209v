"""Unit tests for M3 dye_vocab_registry covering SQLite WAL snapshots and TRAP-54 cache invalidation."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from yarn_spec_query.core.dye_wal_db import DyeWalDatabase, seed_editions_from_payload
from yarn_spec_query.dye_vocab_registry import DyeVocabRegistryService


SEED_PATH = Path(__file__).resolve().parents[1] / "sample_data" / "mill_procurement_queries.json"


class TestDyeVocabRegistry(unittest.TestCase):
    """Verify SQLite WAL edition loading and composite-digest cache invalidation (TRAP-54)."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="test_m3_")
        self.db_path = Path(self._tmpdir.name) / "vocab_wal.db"
        self.db = DyeWalDatabase(self.db_path)
        seed_payload = json.loads(SEED_PATH.read_text(encoding="utf-8"))
        seed_editions_from_payload(self.db, seed_payload)
        self.policy = {
            "policy_version": "2026.11.01",
            "vocab_cache": {"max_entries": 64, "enforce_wal_data_version": True},
            "intent_calibration": {"temperature": 1.35},
        }
        self.registry = DyeVocabRegistryService(self.db, self.policy)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_wal_mode_active_and_initial_snapshot_loads(self) -> None:
        wal = self.db.wal_mode_status()
        self.assertEqual(wal["journal_mode"].lower(), "wal")
        snap = self.registry.get_active_stable_snapshot()
        self.assertEqual(snap.edition_id, "ed-2026-05-stable")
        self.assertGreater(len(snap.vocab_terms), 10)
        self.assertGreater(len(snap.compliance_rules), 3)

    def test_snapshot_cache_hit_when_digest_unchanged(self) -> None:
        snap1 = self.registry.get_edition_snapshot("ed-2026-05-stable")
        snap2 = self.registry.get_edition_snapshot("ed-2026-05-stable")
        self.assertEqual(snap1.composite_digest, snap2.composite_digest)
        tel = self.registry.telemetry()
        self.assertEqual(tel.snapshot_misses, 1)
        self.assertEqual(tel.snapshot_hits, 1)

    def test_trap_54_policy_digest_change_invalidates_snapshot_and_expansion_cache(self) -> None:
        """TRAP-54: Changing policy config must alter composite digest and evict stale expansions."""
        snap_before = self.registry.get_edition_snapshot("ed-2026-05-stable")
        val1, hit1 = self.registry.cached_expansion(snap_before, "q:40S", lambda: {"version": 1})
        val2, hit2 = self.registry.cached_expansion(snap_before, "q:40S", lambda: {"version": 999})
        self.assertFalse(hit1)
        self.assertTrue(hit2)
        self.assertEqual(val1, val2)

        updated_policy = dict(self.policy)
        updated_policy["intent_calibration"] = {"temperature": 1.85}
        new_digest = self.registry.update_policy(updated_policy)
        self.assertNotEqual(new_digest, snap_before.policy_digest)

        snap_after = self.registry.get_edition_snapshot("ed-2026-05-stable")
        self.assertNotEqual(snap_after.composite_digest, snap_before.composite_digest)
        val3, hit3 = self.registry.cached_expansion(snap_after, "q:40S", lambda: {"version": 2})
        self.assertFalse(hit3)
        self.assertEqual(val3["version"], 2)
        self.assertGreaterEqual(self.registry.telemetry().invalidations, 1)

    def test_trap_54_db_vocab_mutation_invalidates_cached_edition_automatically(self) -> None:
        """TRAP-54: Mutating vocabulary rows in SQLite WAL must invalidate cached snapshot and expansions."""
        snap_v1 = self.registry.get_edition_snapshot("ed-2026-05-stable")
        self.assertEqual(snap_v1.lookup_alias("酷丝棉"), [])
        self.registry.cached_expansion(snap_v1, "alias:酷丝棉", lambda: "MISS")

        snap_v2 = self.registry.upsert_vocab_alias(
            edition_id="ed-2026-05-stable",
            term_id="v-cool-cotton",
            alias="酷丝棉",
            canonical_code="C-COOL",
            canonical_name="改性凉感棉",
            edit_cost=0.18,
        )
        self.assertEqual(snap_v2.revision_seq, snap_v1.revision_seq + 1)
        self.assertNotEqual(snap_v2.composite_digest, snap_v1.composite_digest)
        self.assertEqual(len(snap_v2.lookup_alias("酷丝棉")), 1)
        val, hit = self.registry.cached_expansion(snap_v2, "alias:酷丝棉", lambda: "C-COOL")
        self.assertFalse(hit)
        self.assertEqual(val, "C-COOL")
        self.assertEqual(self.registry.telemetry().last_invalidation_reason, "EDITION_PAYLOAD_CHANGED")

    def test_cross_connection_wal_write_detected_via_digest_probe(self) -> None:
        snap1 = self.registry.get_edition_snapshot("ed-2026-06-gray")
        other_registry = DyeVocabRegistryService(self.db, self.policy)
        other_registry.upsert_vocab_alias(
            edition_id="ed-2026-06-gray",
            term_id="v-hemp",
            alias="汉麻",
            canonical_code="HA",
            canonical_name="大麻纤维",
            edit_cost=0.15,
        )
        snap2 = self.registry.get_edition_snapshot("ed-2026-06-gray")
        self.assertEqual(len(snap2.lookup_alias("汉麻")), 1)
        self.assertNotEqual(snap1.composite_digest, snap2.composite_digest)

    def test_explicit_invalidation_and_unknown_edition_error(self) -> None:
        self.registry.get_edition_snapshot("ed-2026-05-stable")
        evicted = self.registry.invalidate_cache("MANUAL_FLUSH")
        self.assertGreaterEqual(evicted, 1)
        self.assertEqual(self.registry.telemetry().last_invalidation_reason, "MANUAL_FLUSH")
        with self.assertRaises(KeyError):
            self.registry.get_edition_snapshot("ed-nonexistent")

    def test_list_editions_ordered_deterministically(self) -> None:
        editions = self.registry.list_editions()
        self.assertEqual([e["edition_id"] for e in editions], ["ed-2026-05-stable", "ed-2026-06-gray"])


if __name__ == "__main__":
    unittest.main()
