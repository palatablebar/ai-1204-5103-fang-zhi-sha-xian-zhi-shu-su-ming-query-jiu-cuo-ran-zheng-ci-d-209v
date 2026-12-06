"""Unit tests for M5 blend_intent_scorer covering TRAP-31 numerical stability and TRAP-44 calibration."""

from __future__ import annotations

import math
import unittest

from yarn_spec_query.blend_intent_scorer import BlendIntentScorerService, ScoreVerdict
from yarn_spec_query.count_parser import CountParserService
from yarn_spec_query.dye_vocab_registry import EditionSnapshot, VocabEntry
from yarn_spec_query.fiber_blend_canon import FiberBlendCanonService


def _make_snapshot(temperature: float = 1.35) -> EditionSnapshot:
    return EditionSnapshot(
        edition_id="ed-intent-test",
        edition_slot="stable",
        revision_seq=1,
        status="ACTIVE",
        temperature=temperature,
        payload_sha256="p1",
        policy_digest="d1",
        composite_digest="c1",
        vocab_terms=(
            VocabEntry("v1", "T/C", "T/C", "涤棉", 0.10, None, "blend_shorthand"),
            VocabEntry("v2", "纯棉", "C", "棉", 0.10, 100.0, "fiber"),
            VocabEntry("v3", "涤纶", "T", "聚酯纤维", 0.10, None, "fiber"),
            VocabEntry("v4", "氨纶", "SP", "聚氨酯弹性纤维", 0.10, None, "fiber"),
            VocabEntry("v5", "活性染", "DYE_REACTIVE", "活性染料染色", 0.15, None, "dye_process"),
        ),
        compliance_rules=(),
        loaded_at="2026-06-15T08:00:00+00:00",
    )


class TestBlendIntentScorer(unittest.TestCase):
    """Verify LogSumExp overflow/underflow immunity (TRAP-31) and temperature abstention (TRAP-44)."""

    def setUp(self) -> None:
        self.policy = {
            "intent_calibration": {
                "temperature": 1.35,
                "min_confidence": 0.56,
                "min_margin": 0.12,
                "max_normalized_entropy": 0.82,
                "ece_bins": 10,
            }
        }
        self.scorer = BlendIntentScorerService(self.policy)
        self.parser = CountParserService()
        self.canon = FiberBlendCanonService()

    def test_trap_31_extreme_positive_and_negative_logits_stay_finite(self) -> None:
        """TRAP-31: Very large positive/negative logits must not raise OverflowError or divide by zero."""
        huge_pos = [1500.0, 1498.5, 1496.0, -800.0, -1200.0]
        probs_pos, lse_pos = self.scorer.stable_probabilities(huge_pos, temperature=1.0)
        self.assertTrue(all(math.isfinite(p) for p in probs_pos))
        self.assertAlmostEqual(sum(probs_pos), 1.0, places=9)
        self.assertTrue(math.isfinite(lse_pos))
        self.assertGreater(probs_pos[0], probs_pos[1])

        huge_neg = [-1500.0, -1501.0, -1505.0, -1510.0, -1520.0]
        probs_neg, lse_neg = self.scorer.stable_probabilities(huge_neg, temperature=1.0)
        self.assertTrue(all(math.isfinite(p) for p in probs_neg))
        self.assertAlmostEqual(sum(probs_neg), 1.0, places=9)
        self.assertTrue(math.isfinite(lse_neg))

    def test_trap_31_shift_invariance_and_non_finite_rejection(self) -> None:
        """TRAP-31: Softmax is shift-invariant and NaN/Inf logits must trigger safe REJECT_NON_FINITE."""
        base = [2.4, 1.1, -0.5, 0.2]
        shifted = [x + 900.0 for x in base]
        p_base, _ = self.scorer.stable_probabilities(base, temperature=1.25)
        p_shifted, _ = self.scorer.stable_probabilities(shifted, temperature=1.25)
        for a, b in zip(p_base, p_shifted):
            self.assertAlmostEqual(a, b, places=10)

        nan_decision = self.scorer.score_raw_logits(
            {"COUNT_AND_BLEND_SPEC": float("nan"), "FILAMENT_DENIER_SPEC": 1.0}
        )
        self.assertTrue(nan_decision.abstained)
        self.assertEqual(nan_decision.verdict, ScoreVerdict.REJECT_NON_FINITE)

    def test_trap_44_temperature_scaling_calibrates_overconfident_logits_and_abstains(self) -> None:
        """TRAP-44: Raising temperature flattens overconfident scores and activates low-confidence abstention."""
        logits = {
            "COUNT_AND_BLEND_SPEC": 1.6,
            "FILAMENT_DENIER_SPEC": 0.9,
            "PURE_FIBER_STAPLE_SPEC": 0.7,
            "DYE_PROCESS_COMPLIANCE_QUERY": 0.1,
            "OUT_OF_DOMAIN_AMBIGUOUS": -0.3,
        }
        sharp = self.scorer.score_raw_logits(logits, temperature=0.4)
        calibrated = self.scorer.score_raw_logits(logits, temperature=2.2)

        self.assertGreater(sharp.confidence, calibrated.confidence)
        self.assertEqual(sharp.verdict, ScoreVerdict.ACCEPT)
        self.assertTrue(calibrated.abstained)
        self.assertIn(
            calibrated.verdict,
            {ScoreVerdict.REJECT_LOW_CONFIDENCE, ScoreVerdict.REJECT_AMBIGUOUS_TIE, ScoreVerdict.REJECT_HIGH_ENTROPY},
        )

    def test_trap_44_exact_tie_triggers_ambiguous_abstention(self) -> None:
        """TRAP-44: Near-tied top-2 logits must abstain with REJECT_AMBIGUOUS_TIE."""
        tie_logits = {
            "COUNT_AND_BLEND_SPEC": 3.00,
            "PURE_FIBER_STAPLE_SPEC": 2.98,
            "FILAMENT_DENIER_SPEC": -1.0,
            "DYE_PROCESS_COMPLIANCE_QUERY": -1.5,
            "OUT_OF_DOMAIN_AMBIGUOUS": -2.0,
        }
        decision = self.scorer.score_raw_logits(tie_logits, temperature=1.35)
        self.assertTrue(decision.abstained)
        self.assertEqual(decision.verdict, ScoreVerdict.REJECT_AMBIGUOUS_TIE)
        self.assertIsNone(decision.selected_intent)

    def test_clear_blend_query_accepted_and_noise_query_abstained(self) -> None:
        snap = _make_snapshot(temperature=1.2)
        parsed_ok = self.parser.parse("T/C 65/35 32Ne 坯布")
        graph_ok = self.canon.canonicalize(parsed_ok, snap)
        dec_ok = self.scorer.score_query(parsed_ok, graph_ok, snap)
        self.assertEqual(dec_ok.verdict, ScoreVerdict.ACCEPT)
        self.assertEqual(dec_ok.selected_intent, "COUNT_AND_BLEND_SPEC")

        parsed_noise = self.parser.parse("??? 随便看看 无关词")
        graph_noise = self.canon.canonicalize(parsed_noise, snap)
        dec_noise = self.scorer.score_query(parsed_noise, graph_noise, snap)
        self.assertTrue(dec_noise.abstained)
        self.assertEqual(dec_noise.verdict, ScoreVerdict.REJECT_OUT_OF_DOMAIN)

    def test_expected_calibration_error_computation(self) -> None:
        well_calibrated = [(0.9, True), (0.9, True), (0.9, True), (0.9, True), (0.9, False)]
        overconfident = [(0.99, True), (0.99, False), (0.99, False), (0.99, False), (0.99, False)]
        summary_good = self.scorer.compute_batch_calibration(well_calibrated, temperature=1.35)
        summary_bad = self.scorer.compute_batch_calibration(overconfident, temperature=0.30)
        self.assertLess(summary_good.expected_calibration_error, summary_bad.expected_calibration_error)
        self.assertEqual(summary_good.sample_count, 5)

    def test_invalid_temperature_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            self.scorer.stable_probabilities([1.0, 2.0], temperature=0.0)
        with self.assertRaises(ValueError):
            self.scorer.stable_probabilities([1.0, 2.0], temperature=-0.5)


if __name__ == "__main__":
    unittest.main()
