"""Unit tests for M6 gray_edition_switch covering TRAP-26 optimistic-lock CAS switching."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from yarn_spec_query.core.dye_wal_db import DyeWalDatabase, seed_editions_from_payload
from yarn_spec_query.dye_vocab_registry import DyeVocabRegistryService
from yarn_spec_query.gray_edition_switch import (
    GrayEditionSwitchService,
    StaleEditionConflictError,
    SwitchOutcome,
)


SEED_PATH = Path(__file__).resolve().parents[1] / "sample_data" / "mill_procurement_queries.json"


class TestGrayEditionSwitch(unittest.TestCase):
    """Verify optimistic-lock CAS edition transitions and stale update rejection (TRAP-26)."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="test_m6_")
        self.db_path = Path(self._tmpdir.name) / "switch_wal.db"
        self.db = DyeWalDatabase(self.db_path)
        seed_payload = json.loads(SEED_PATH.read_text(encoding="utf-8"))
        seed_editions_from_payload(self.db, seed_payload)
        self.policy = {
            "vocab_cache": {"max_entries": 64},
            "gray_switch": {
                "min_gray_pct": 0,
                "max_gray_pct": 100,
                "require_canary_before_full_promote": True,
            },
        }
        self.registry = DyeVocabRegistryService(self.db, self.policy)
        self.switcher = GrayEditionSwitchService(self.db, self.registry, self.policy)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_trap_26_stale_cas_traffic_update_rejected_without_mutation(self) -> None:
        """TRAP-26: Concurrent writer supplying stale CAS version must fail with CONFLICT_STALE_CAS."""
        initial = self.switcher.current_state()
        self.assertEqual(initial.cas_version, 1)

        first = self.switcher.set_gray_traffic(
            expected_cas_version=1,
            new_gray_pct=40,
            operator="ops-alice",
            reason="Ramp gray canary to 40%",
        )
        self.assertTrue(first.applied)
        self.assertEqual(first.cas_version_after, 2)

        # Operator Bob still holds stale cas_version=1 and attempts to set 10%.
        stale = self.switcher.set_gray_traffic(
            expected_cas_version=1,
            new_gray_pct=10,
            operator="ops-bob",
            reason="Stale overwrite attempt",
        )
        self.assertFalse(stale.applied)
        self.assertEqual(stale.outcome, SwitchOutcome.CONFLICT_STALE_CAS)
        self.assertEqual(self.switcher.current_state().gray_traffic_pct, 40)
        self.assertEqual(self.switcher.current_state().cas_version, 2)

    def test_trap_26_raise_on_conflict_throws_stale_edition_error(self) -> None:
        """TRAP-26: raise_on_conflict=True surfaces StaleEditionConflictError with actual CAS version."""
        with self.assertRaises(StaleEditionConflictError) as ctx:
            self.switcher.promote_gray_to_stable(
                expected_cas_version=99,
                operator="ops-stale",
                reason="Wrong CAS promotion",
                raise_on_conflict=True,
            )
        self.assertEqual(ctx.exception.expected_cas, 99)
        self.assertEqual(ctx.exception.actual_cas, 1)

    def test_promote_gray_to_stable_updates_wal_and_invalidates_registry_cache(self) -> None:
        # Warm cache first so invalidation count > 0.
        self.registry.get_edition_snapshot("ed-2026-05-stable")
        self.registry.get_edition_snapshot("ed-2026-06-gray")

        state = self.switcher.current_state()
        receipt = self.switcher.promote_gray_to_stable(
            expected_cas_version=state.cas_version,
            operator="release-lead",
            reason="Promote verified canary",
        )
        self.assertTrue(receipt.applied)
        self.assertEqual(receipt.next_stable_id, "ed-2026-06-gray")
        self.assertIsNone(receipt.next_gray_id)
        self.assertGreaterEqual(receipt.cache_entries_invalidated, 2)
        self.assertEqual(self.registry.get_active_stable_snapshot().edition_id, "ed-2026-06-gray")

    def test_promote_requires_nonzero_canary_exposure_unless_bypassed(self) -> None:
        r1 = self.switcher.set_gray_traffic(1, 0, "ops", "Pause gray to 0%")
        self.assertTrue(r1.applied)
        blocked = self.switcher.promote_gray_to_stable(2, "ops", "Promote at 0%")
        self.assertFalse(blocked.applied)
        self.assertEqual(blocked.outcome, SwitchOutcome.REJECTED_NO_CANARY)

        forced = self.switcher.promote_gray_to_stable(
            2, "ops", "Emergency bypass", bypass_canary_check=True
        )
        self.assertTrue(forced.applied)

    def test_rollback_restores_previous_stable_edition_and_records_audit(self) -> None:
        prom = self.switcher.promote_gray_to_stable(1, "ops", "Promote")
        self.assertTrue(prom.applied)
        rbk = self.switcher.rollback_to_edition(
            expected_cas_version=prom.cas_version_after,
            target_edition_id="ed-2026-05-stable",
            operator="oncall",
            reason="Rollback after dyehouse regression",
        )
        self.assertTrue(rbk.applied)
        self.assertEqual(self.switcher.current_state().stable_edition_id, "ed-2026-05-stable")
        self.assertEqual(self.switcher.current_state().gray_edition_id, "ed-2026-06-gray")
        history = self.switcher.switch_history(limit=5)
        self.assertGreaterEqual(len(history), 2)

    def test_deterministic_hash_bucket_routing_stability(self) -> None:
        d1 = self.switcher.resolve_edition("shaoxing-knit-mill", "JC40S/2 纯棉")
        d2 = self.switcher.resolve_edition("shaoxing-knit-mill", "JC40S/2 纯棉")
        self.assertEqual(d1.hash_bucket, d2.hash_bucket)
        self.assertEqual(d1.edition_id, d2.edition_id)

        forced_gray = self.switcher.resolve_edition("shaoxing-knit-mill", "JC40S/2", force_slot="gray")
        self.assertEqual(forced_gray.edition_id, "ed-2026-06-gray")
        self.assertTrue(forced_gray.forced)

    def test_invalid_percentage_and_unknown_edition_rejected(self) -> None:
        bad_pct = self.switcher.set_gray_traffic(1, 150, "ops", "Invalid pct")
        self.assertFalse(bad_pct.applied)
        self.assertEqual(bad_pct.outcome, SwitchOutcome.REJECTED_INVALID_PCT)

        bad_ed = self.switcher.set_gray_traffic(
            1, 25, "ops", "Unknown edition", gray_edition_id="ed-missing"
        )
        self.assertFalse(bad_ed.applied)
        self.assertEqual(bad_ed.outcome, SwitchOutcome.REJECTED_UNKNOWN_EDITION)


if __name__ == "__main__":
    unittest.main()
