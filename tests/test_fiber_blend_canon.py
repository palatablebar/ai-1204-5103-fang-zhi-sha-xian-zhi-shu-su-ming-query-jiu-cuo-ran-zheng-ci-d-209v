"""Unit tests for M2 fiber_blend_canon covering beam pruning, deduplication, and TRAP-49."""

from __future__ import annotations

import unittest

from yarn_spec_query.count_parser import CountParserService
from yarn_spec_query.dye_vocab_registry import EditionSnapshot, VocabEntry
from yarn_spec_query.fiber_blend_canon import FiberBlendCanonService


def _make_snapshot(extra_terms: tuple[VocabEntry, ...] = ()) -> EditionSnapshot:
    base_terms = (
        VocabEntry("v1", "JC", "C", "精梳棉", 0.15, 100.0, "fiber"),
        VocabEntry("v2", "精疏棉", "C", "精梳棉", 0.45, 100.0, "typo"),
        VocabEntry("v3", "T/C", "T/C", "涤棉", 0.10, None, "blend_shorthand"),
        VocabEntry("v4", "CVC", "C/T", "棉涤CVC", 0.12, None, "blend_shorthand"),
        VocabEntry("v5", "莫代而", "MD", "莫代尔", 0.50, None, "typo"),
        VocabEntry("v6", "拉架", "SP", "聚氨酯弹性纤维", 0.22, None, "dialect"),
        VocabEntry("v7", "人棉", "V", "粘胶纤维", 0.20, None, "fiber"),
        VocabEntry("v8", "涤纶", "T", "聚酯纤维", 0.10, None, "fiber"),
        VocabEntry("v9", "纯棉", "C", "棉", 0.10, 100.0, "fiber"),
        VocabEntry("v10", "活性染", "DYE_REACTIVE", "活性染料染色", 0.15, None, "dye_process"),
    )
    return EditionSnapshot(
        edition_id="ed-test-blend",
        edition_slot="stable",
        revision_seq=1,
        status="ACTIVE",
        temperature=1.3,
        payload_sha256="abc123",
        policy_digest="pol123",
        composite_digest="comp123",
        vocab_terms=base_terms + extra_terms,
        compliance_rules=(),
        loaded_at="2026-06-15T08:00:00+00:00",
    )


class TestFiberBlendCanon(unittest.TestCase):
    """Verify fiber blend ratio normalization and bounded beam rewrite graphs (TRAP-49)."""

    def setUp(self) -> None:
        self.parser = CountParserService()
        self.service = FiberBlendCanonService(
            {
                "blend_rewrite": {
                    "beam_width": 4,
                    "max_edit_cost": 2.0,
                    "ratio_sum_tolerance": 1.5,
                    "strict_ratio_min_sum": 95.0,
                    "strict_ratio_max_sum": 105.0,
                }
            }
        )

    def test_shorthand_tc_and_cvc_ratio_ordering(self) -> None:
        snap = _make_snapshot()
        parsed_tc = self.parser.parse("T/C 65/35 32S 坯布")
        graph_tc = self.service.canonicalize(parsed_tc, snap)
        self.assertIsNotNone(graph_tc.best_candidate)
        assert graph_tc.best_candidate is not None
        self.assertTrue(graph_tc.best_candidate.ratio_valid)
        self.assertEqual(graph_tc.best_candidate.blend_formula, "T65/C35")

        parsed_cvc = self.parser.parse("CVC 60/40 40S/2")
        graph_cvc = self.service.canonicalize(parsed_cvc, snap)
        assert graph_cvc.best_candidate is not None
        self.assertEqual(graph_cvc.best_candidate.blend_formula, "C60/T40")

    def test_typo_and_dialect_alias_correction_with_dye_tag(self) -> None:
        snap = _make_snapshot()
        parsed = self.parser.parse("JC40S/2 精疏棉 活性染")
        graph = self.service.canonicalize(parsed, snap)
        assert graph.best_candidate is not None
        self.assertTrue(graph.best_candidate.ratio_valid)
        self.assertEqual(graph.best_candidate.blend_formula, "C100")
        self.assertIn("DYE_REACTIVE", graph.best_candidate.dye_tags)
        self.assertGreaterEqual(len(graph.nodes), 2)
        self.assertGreaterEqual(len(graph.edges), 1)

    def test_trap_49_beam_width_and_canonical_deduplication_prevent_explosion(self) -> None:
        """TRAP-49: Ambiguous multi-alias slots must stay bounded by beam_width and deduplicate states."""
        ambiguous_terms = (
            VocabEntry("a1", "冰丝", "V", "粘胶纤维", 0.20, None, "dialect"),
            VocabEntry("a2", "冰丝", "N", "聚酰胺纤维", 0.35, None, "dialect"),
            VocabEntry("a3", "冰丝", "T", "聚酯纤维", 0.55, None, "dialect"),
            VocabEntry("b1", "弹力丝", "SP", "聚氨酯弹性纤维", 0.18, None, "dialect"),
            VocabEntry("b2", "弹力丝", "PTT", "索罗娜", 0.30, None, "dialect"),
            VocabEntry("b3", "弹力丝", "T", "聚酯纤维", 0.40, None, "dialect"),
            VocabEntry("c1", "仿麻", "T", "聚酯纤维", 0.25, None, "dialect"),
            VocabEntry("c2", "仿麻", "L", "亚麻", 0.32, None, "dialect"),
            VocabEntry("c3", "仿麻", "V", "粘胶纤维", 0.45, None, "dialect"),
        )
        snap = _make_snapshot(extra_terms=ambiguous_terms)
        parsed = self.parser.parse("40S 冰丝50% 弹力丝30% 仿麻20%")
        graph = self.service.canonicalize(parsed, snap)
        # Naive Cartesian product has 3*3*3 = 27 terminal states; beam_width=4 bounds candidates <= 4.
        self.assertLessEqual(len(graph.candidates), 4)
        self.assertGreater(graph.beam_stats["states_pruned_beam"], 0)
        assert graph.best_candidate is not None
        self.assertTrue(graph.best_candidate.ratio_valid)

    def test_trap_49_rejects_out_of_range_ratio_sum_and_negative_percentages(self) -> None:
        """TRAP-49: Blend sums >105% or negative ratios must be flagged invalid, never silently corrupted."""
        snap = _make_snapshot()
        over_parsed = self.parser.parse("40S 精疏棉80% 人棉40%")
        over_graph = self.service.canonicalize(over_parsed, snap)
        assert over_graph.best_candidate is not None
        self.assertFalse(over_graph.best_candidate.ratio_valid)
        self.assertAlmostEqual(over_graph.best_candidate.ratio_sum, 120.0, places=2)
        self.assertTrue(any(f.startswith("RATIO_SUM_OUT_OF_RANGE:") for f in over_graph.degraded_flags))

        neg_parsed = self.parser.parse("60Nm/3 涤纶-10% 纯棉50%")
        neg_graph = self.service.canonicalize(neg_parsed, snap)
        assert neg_graph.best_candidate is not None
        self.assertFalse(neg_graph.best_candidate.ratio_valid)
        self.assertTrue(any(f.startswith("NEGATIVE_RATIO_REJECTED:") for f in neg_graph.degraded_flags))

    def test_minor_rounding_tolerance_rescales_cleanly_to_100(self) -> None:
        snap = _make_snapshot()
        parsed = self.parser.parse("50S 莫代而94.5% 拉架5%")
        graph = self.service.canonicalize(parsed, snap)
        assert graph.best_candidate is not None
        self.assertTrue(graph.best_candidate.ratio_valid)
        total_pct = sum(c.ratio_pct for c in graph.best_candidate.components)
        self.assertAlmostEqual(total_pct, 100.0, places=1)
        self.assertTrue(any(f.startswith("RATIO_MINOR_RESCALED:") for f in graph.degraded_flags))

    def test_single_missing_complement_ratio_is_inferred(self) -> None:
        snap = _make_snapshot()
        parsed = self.parser.parse("32S 涤纶65% 纯棉")
        graph = self.service.canonicalize(parsed, snap)
        assert graph.best_candidate is not None
        self.assertTrue(graph.best_candidate.ratio_valid)
        self.assertEqual(graph.best_candidate.blend_formula, "T65/C35")
        self.assertTrue(any(f.startswith("RATIO_INFERRED_COMPLEMENT:") for f in graph.degraded_flags))

    def test_edit_budget_pruning_and_explain_summary(self) -> None:
        strict_service = FiberBlendCanonService({"blend_rewrite": {"beam_width": 4, "max_edit_cost": 0.30}})
        snap = _make_snapshot()
        parsed = self.parser.parse("50S 莫代而95% 拉架5%")
        graph = strict_service.canonicalize(parsed, snap)
        self.assertGreater(graph.beam_stats["states_pruned_budget"], 0)
        summary = strict_service.explain_best_formula(graph)
        self.assertIn("blend_formula", summary)
        self.assertEqual(strict_service.stats()["rewrites_total"], 1)

    def test_core_spun_group_merges_count_labels_in_rewrite(self) -> None:
        """Core-spun `+` segments surface as one count label in the canonical rewrite."""
        snap = _make_snapshot()
        parsed = self.parser.parse("16S/1+70D 拉架100%")
        graph = self.service.canonicalize(parsed, snap)
        assert graph.best_candidate is not None
        self.assertEqual(graph.best_candidate.count_labels, ("16Ne+70D",))
        self.assertIn("16Ne+70D", graph.best_candidate.canonical_query)

    def test_derive_fiber_weights_ratio_fallback_and_default(self) -> None:
        snap = _make_snapshot()
        # Ratio-valid blend -> conserved proportions drive the conversion basis.
        parsed_ok = self.parser.parse("T/C 65/35 32S 坯布")
        graph_ok = self.service.canonicalize(parsed_ok, snap)
        weights, mode = self.service.derive_fiber_weights(graph_ok)
        self.assertEqual(mode, "ratio")
        self.assertAlmostEqual(weights["T"], 0.65, places=6)
        self.assertAlmostEqual(weights["C"], 0.35, places=6)

        # Out-of-range three-component blend missing valid ratios -> equal-weight fallback.
        parsed_bad = self.parser.parse("40S 精疏棉80% 人棉40%")
        graph_bad = self.service.canonicalize(parsed_bad, snap)
        assert graph_bad.best_candidate is not None
        self.assertFalse(graph_bad.best_candidate.ratio_valid)
        weights_bad, mode_bad = self.service.derive_fiber_weights(graph_bad)
        self.assertEqual(mode_bad, "equal_fallback")
        self.assertAlmostEqual(sum(weights_bad.values()), 1.0, places=9)
        self.assertEqual(set(weights_bad), {"C", "V"})

        # No fiber recalled -> default basis, no weights.
        parsed_none = self.parser.parse("??? 随便看看")
        graph_none = self.service.canonicalize(parsed_none, snap)
        weights_none, mode_none = self.service.derive_fiber_weights(graph_none)
        self.assertEqual(mode_none, "default")
        self.assertEqual(weights_none, {})


if __name__ == "__main__":
    unittest.main()
