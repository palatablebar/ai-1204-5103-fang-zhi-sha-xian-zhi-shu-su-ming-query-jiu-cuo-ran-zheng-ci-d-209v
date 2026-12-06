"""Unit tests for M4 azo_ban_filter covering TRAP-19 rule precedence and TRAP-25 UTC windows."""

from __future__ import annotations

import unittest

from yarn_spec_query.azo_ban_filter import AzoBanFilterService, ComplianceVerdict, WindowStatus
from yarn_spec_query.dye_vocab_registry import DyeComplianceRule, EditionSnapshot


def _build_snapshot(rules: tuple[DyeComplianceRule, ...]) -> EditionSnapshot:
    return EditionSnapshot(
        edition_id="ed-compliance-test",
        edition_slot="stable",
        revision_seq=1,
        status="ACTIVE",
        temperature=1.3,
        payload_sha256="hash",
        policy_digest="pol",
        composite_digest="comp",
        vocab_terms=(),
        compliance_rules=rules,
        loaded_at="2026-06-15T08:00:00+00:00",
    )


class TestAzoBanFilter(unittest.TestCase):
    """Verify multi-rule precedence determinism (TRAP-19) and half-open UTC windowing (TRAP-25)."""

    def setUp(self) -> None:
        self.service = AzoBanFilterService(
            {
                "azo_compliance": {
                    "default_reference_utc": "2026-06-15T08:00:00+00:00",
                    "hard_block_non_overridable": True,
                    "min_colorfastness_grade": 3.5,
                }
            }
        )
        self.rules = (
            DyeComplianceRule(
                rule_id="FASTNESS-WARN-020",
                dye_keyword="硫化黑",
                chemical_family="sulfur_dye",
                action="WARN",
                priority=40,
                non_overridable=False,
                min_fastness=3.5,
                effective_from="2025-01-01T00:00:00+00:00",
                effective_to=None,
                regulation_ref="FZ/T 73008",
            ),
            DyeComplianceRule(
                rule_id="ECO-ALLOW-090",
                dye_keyword="环保替代",
                chemical_family="eco_whitelist",
                action="ALLOW_OVERRIDE",
                priority=85,
                non_overridable=False,
                min_fastness=None,
                effective_from="2025-01-01T00:00:00+00:00",
                effective_to=None,
                regulation_ref="Mill Eco Whitelist",
            ),
            DyeComplianceRule(
                rule_id="AZO-OEKO-010",
                dye_keyword="分散蓝106",
                chemical_family="allergenic_disperse",
                action="QUARANTINE",
                priority=75,
                non_overridable=False,
                min_fastness=4.0,
                effective_from="2025-01-01T00:00:00+00:00",
                effective_to="2027-01-01T00:00:00+00:00",
                regulation_ref="OEKO-TEX 100",
            ),
            DyeComplianceRule(
                rule_id="AZO-GB-001",
                dye_keyword="联苯胺",
                chemical_family="carcinogenic_amine",
                action="HARD_BLOCK",
                priority=100,
                non_overridable=True,
                min_fastness=None,
                effective_from="2024-01-01T00:00:00+00:00",
                effective_to=None,
                regulation_ref="GB 18401-2010",
            ),
            DyeComplianceRule(
                rule_id="AZO-TZ-003",
                dye_keyword="分散黄3",
                chemical_family="disperse_azo",
                action="HARD_BLOCK",
                priority=100,
                non_overridable=True,
                min_fastness=None,
                effective_from="2026-06-01T00:00:00+08:00",
                effective_to="2026-12-01T00:00:00+08:00",
                regulation_ref="REACH 2026",
            ),
        )

    def test_trap_19_hard_block_cannot_be_masked_by_allow_override_or_rule_order(self) -> None:
        """TRAP-19: HARD_BLOCK must win over ALLOW_OVERRIDE and WARN regardless of rule input order."""
        snap_fwd = _build_snapshot(self.rules)
        snap_rev = _build_snapshot(tuple(reversed(self.rules)))
        query = "40S 纯棉 联苯胺 环保替代 硫化黑"

        ticket_fwd = self.service.inspect(query, snap_fwd, "2026-06-15T08:00:00+00:00", 4.0)
        ticket_rev = self.service.inspect(query, snap_rev, "2026-06-15T08:00:00+00:00", 4.0)

        self.assertEqual(ticket_fwd.verdict, ComplianceVerdict.BLOCKED)
        self.assertEqual(ticket_rev.verdict, ComplianceVerdict.BLOCKED)
        self.assertEqual(ticket_fwd.winning_rule_id, "AZO-GB-001")
        self.assertEqual(ticket_rev.winning_rule_id, "AZO-GB-001")
        self.assertIn("联苯胺", ticket_fwd.blocked_terms)
        self.assertTrue(any("OVERRIDE_DENIED" in note for note in ticket_fwd.audit_notes))

    def test_allow_override_permits_lower_priority_quarantine_with_audit_note(self) -> None:
        snap = _build_snapshot(self.rules)
        ticket = self.service.inspect("75D 涤纶 分散蓝106 环保替代", snap, "2026-06-15T08:00:00+00:00", 4.5)
        self.assertEqual(ticket.verdict, ComplianceVerdict.PASS)
        self.assertFalse(ticket.blocked)
        self.assertEqual(ticket.winning_rule_id, "ECO-ALLOW-090")
        self.assertTrue(any("OVERRIDE_APPLIED" in note for note in ticket.audit_notes))

    def test_trap_25_half_open_window_exact_boundaries_and_timezone_alignment(self) -> None:
        """TRAP-25: Enforce [start_utc, end_utc) half-open bounds across +08:00 and Z offsets."""
        snap = _build_snapshot(self.rules)
        # 2026-06-01T00:00:00+08:00 == 2026-05-31T16:00:00Z
        before_start = self.service.inspect("分散黄3 32S", snap, "2026-05-31T15:59:59Z")
        at_start = self.service.inspect("分散黄3 32S", snap, "2026-05-31T16:00:00Z")
        # End is 2026-12-01T00:00:00+08:00 == 2026-11-30T16:00:00Z (exclusive!)
        before_end = self.service.inspect("分散黄3 32S", snap, "2026-11-30T15:59:59Z")
        at_end = self.service.inspect("分散黄3 32S", snap, "2026-11-30T16:00:00Z")

        self.assertEqual(before_start.verdict, ComplianceVerdict.PASS)
        self.assertEqual(before_start.window_skipped_hits[0].window_status, WindowStatus.NOT_YET_EFFECTIVE)
        self.assertEqual(at_start.verdict, ComplianceVerdict.BLOCKED)
        self.assertEqual(before_end.verdict, ComplianceVerdict.BLOCKED)
        self.assertEqual(at_end.verdict, ComplianceVerdict.PASS)
        self.assertEqual(at_end.window_skipped_hits[0].window_status, WindowStatus.EXPIRED)

    def test_trap_25_rejects_naive_timestamps_without_timezone(self) -> None:
        """TRAP-25: Naive ISO timestamps must raise ValueError to prevent silent local-tz drift."""
        snap = _build_snapshot(self.rules)
        with self.assertRaises(ValueError):
            self.service.inspect("联苯胺 40S", snap, "2026-06-15T08:00:00")

    def test_colorfastness_floor_triggers_warn_and_quarantine(self) -> None:
        snap = _build_snapshot(self.rules)
        warn_ticket = self.service.inspect("40S 纯棉 活性染", snap, "2026-06-15T08:00:00+00:00", 3.0)
        self.assertEqual(warn_ticket.verdict, ComplianceVerdict.WARN)
        self.assertTrue(warn_ticket.fastness_violation)

        quarantine_ticket = self.service.inspect("40S 纯棉 活性染", snap, "2026-06-15T08:00:00+00:00", 2.0)
        self.assertEqual(quarantine_ticket.verdict, ComplianceVerdict.QUARANTINE)
        self.assertTrue(quarantine_ticket.fastness_violation)

    def test_clean_query_passes_without_hits(self) -> None:
        snap = _build_snapshot(self.rules)
        ticket = self.service.inspect("JC40S/2 精梳棉 活性染", snap, "2026-06-15T08:00:00+00:00", 4.2)
        self.assertEqual(ticket.verdict, ComplianceVerdict.PASS)
        self.assertEqual(len(ticket.active_hits), 0)
        self.assertIsNone(ticket.winning_rule_id)

    def test_check_rule_active_helper_handles_invalid_inverted_window(self) -> None:
        status = self.service.check_rule_active(
            effective_from="2026-08-01T00:00:00Z",
            effective_to="2026-07-01T00:00:00Z",
            reference_utc_iso="2026-07-15T00:00:00Z",
        )
        self.assertEqual(status, WindowStatus.INVALID_WINDOW.value)


if __name__ == "__main__":
    unittest.main()
