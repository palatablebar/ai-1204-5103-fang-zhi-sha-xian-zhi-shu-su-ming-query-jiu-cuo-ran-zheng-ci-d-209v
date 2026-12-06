"""Unit tests for M1 count_parser covering mixed Ne/Nm/D/Tex parsing and TRAP-45 offset alignment."""

from __future__ import annotations

import unicodedata
import unittest

from yarn_spec_query.count_parser import CountParserService, CountSystem


class TestCountParser(unittest.TestCase):
    """Verify yarn count conversion accuracy and raw character-level offset fidelity (TRAP-45)."""

    def setUp(self) -> None:
        self.service = CountParserService(
            {
                "count_conversion": {
                    "ne_to_tex_factor": 590.5,
                    "nm_to_tex_factor": 1000.0,
                    "denier_to_tex_divisor": 9.0,
                    "min_reasonable_tex": 1.0,
                    "max_reasonable_tex": 2500.0,
                }
            }
        )

    def test_mixed_ne_denier_and_filament_extraction(self) -> None:
        query = "JC40S/2 精梳棉 + 150D/48F 涤纶低弹丝"
        res = self.service.parse(query)
        self.assertEqual(len(res.spans), 2)
        self.assertEqual(res.spans[0].system, CountSystem.NE)
        self.assertEqual(res.spans[0].nominal_value, 40.0)
        self.assertEqual(res.spans[0].ply, 2)
        self.assertAlmostEqual(res.spans[0].single_tex, 590.5 / 40.0, places=4)
        self.assertAlmostEqual(res.spans[0].resultant_tex, (590.5 / 40.0) * 2.0, places=4)
        self.assertEqual(res.spans[1].system, CountSystem.DENIER)
        self.assertEqual(res.spans[1].filament_count, 48)
        self.assertEqual(res.spans[1].canonical_label, "150D/48F")
        self.assertTrue(self.service.verify_span_slices(res))

    def test_nm_prefix_ply_and_suffix_ply_conversion(self) -> None:
        query = "2/48Nm 羊毛混纺 对照 60Nm/3 精纺纱"
        res = self.service.parse(query)
        self.assertEqual(len(res.spans), 2)
        self.assertEqual(res.spans[0].canonical_label, "2/48Nm")
        self.assertEqual(res.spans[0].ply, 2)
        self.assertAlmostEqual(res.spans[0].resultant_tex, (1000.0 / 48.0) * 2.0, places=3)
        self.assertEqual(res.spans[1].canonical_label, "3/60Nm")
        self.assertEqual(res.spans[1].ply, 3)
        self.assertTrue(self.service.verify_span_slices(res))

    def test_trap_45_fullwidth_nfkc_expansion_and_zero_width_alignment(self) -> None:
        """TRAP-45: Ensure raw_start/raw_end never drift after NFKC expansion or zero-width removal."""
        raw = "™\u200b½英寸\u00a0４０Ｓ／２\u200b×１５０Ｄ"
        res = self.service.parse(raw)
        self.assertEqual(len(res.spans), 2)
        self.assertTrue(res.offset_drift_detected)
        self.assertTrue(self.service.verify_span_slices(res))

        # Anti-naive check: slicing raw with NFKC-only indices yields corrupted tokens.
        naive_nfkc = unicodedata.normalize("NFKC", raw).replace("\u200b", "")
        naive_idx = naive_nfkc.index("40S/2")
        self.assertNotEqual(raw[naive_idx : naive_idx + 5], "４０Ｓ／２")

        first = res.spans[0]
        second = res.spans[1]
        self.assertEqual(raw[first.raw_start : first.raw_end], "４０Ｓ／２")
        self.assertEqual(raw[second.raw_start : second.raw_end], "１５０Ｄ")
        self.assertTrue(any(code.startswith("ZERO_WIDTH_CHARS:") for code in res.anomalies))
        self.assertTrue(any(code.startswith("NFKC_EXPANSION:") for code in res.anomalies))

    def test_trap_45_embedded_zero_width_inside_single_token(self) -> None:
        """TRAP-45: Zero-width space inside a single token must still span the full raw token."""
        raw = "坯布规格 32\u200bNe/\u200b2 精梳"
        res = self.service.parse(raw)
        self.assertEqual(len(res.spans), 1)
        span = res.spans[0]
        self.assertEqual(span.canonical_label, "32Ne/2")
        self.assertEqual(raw[span.raw_start : span.raw_end], "32\u200bNe/\u200b2")
        self.assertTrue(self.service.verify_span_slices(res))

    def test_zero_and_extreme_out_of_range_counts_flagged(self) -> None:
        raw = "0Ne 和 99999D 异常支数"
        res = self.service.parse(raw)
        self.assertEqual(len(res.spans), 2)
        self.assertFalse(res.spans[0].is_valid)
        self.assertEqual(res.spans[0].anomaly_code, "ZERO_OR_NEGATIVE_COUNT")
        self.assertFalse(res.spans[1].is_valid)
        self.assertEqual(res.spans[1].anomaly_code, "TEX_OUT_OF_RANGE")
        self.assertEqual(len(res.valid_spans), 0)

    def test_tex_unit_and_summary_statistics(self) -> None:
        raw = "14.8Tex/2 叠加 18.5Tex"
        res = self.service.parse(raw)
        self.assertEqual(len(res.valid_spans), 2)
        summary = self.service.summarize_spans(res.spans)
        self.assertEqual(summary["valid_count"], 2)
        self.assertEqual(summary["systems"], ["Tex"])
        self.assertAlmostEqual(summary["combined_resultant_tex"], 14.8 * 2 + 18.5, places=3)

    def test_empty_and_non_count_queries_behave_safely(self) -> None:
        res = self.service.parse("纯棉活性染无支数说明")
        self.assertEqual(len(res.spans), 0)
        self.assertFalse(res.offset_drift_detected)
        self.assertEqual(self.service.stats()["parsed_total"], 1)
        with self.assertRaises(TypeError):
            self.service.parse(12345)  # type: ignore[arg-type]


class TestCoreSpunCompositeGrouping(unittest.TestCase):
    """Core-spun composite filament: `+`-joined segments merge into one total tex with offsets intact."""

    def setUp(self) -> None:
        self.service = CountParserService(
            {
                "count_conversion": {
                    "ne_to_tex_factor": 590.5,
                    "nm_to_tex_factor": 1000.0,
                    "denier_to_tex_divisor": 9.0,
                    "min_reasonable_tex": 1.0,
                    "max_reasonable_tex": 2500.0,
                    "fiber_ne_basis": {"C": 590.5, "L": 1653.5},
                }
            }
        )

    def test_core_spun_plus_segments_form_single_total_tex(self) -> None:
        raw = "16S/1+70D氨纶 硫化黑 弹力牛仔纱"
        res = self.service.parse(raw)
        self.assertEqual(len(res.spans), 2)
        self.assertEqual(len(res.composite_groups), 1)
        group = res.composite_groups[0]
        self.assertTrue(group.is_valid)
        self.assertEqual(group.member_indices, (0, 1))
        self.assertEqual(group.systems, ("Ne", "D"))
        expected = 590.5 / 16.0 + 70.0 / 9.0
        self.assertAlmostEqual(group.total_tex, expected, places=4)
        # Group surface covers the joiner; every member still slices back to raw offsets.
        self.assertEqual(raw[group.raw_start : group.raw_end], "16S/1+70D")
        self.assertTrue(self.service.verify_span_slices(res))
        self.assertTrue(self.service.verify_group_slices(res))
        # Downstream ranking sees one total-tex figure, not two isolated segments.
        self.assertEqual(len(res.tex_summary()), 1)
        self.assertAlmostEqual(res.tex_summary()[0], expected, places=4)
        self.assertEqual(res.count_spec_labels(), ("16Ne+70D",))
        summary = self.service.summarize_result(res)
        self.assertEqual(summary["composite_group_count"], 1)
        self.assertAlmostEqual(summary["composite_total_tex"], expected, places=3)

    def test_cross_joined_and_text_interrupted_counts_not_grouped(self) -> None:
        res = self.service.parse("T/C 65/35 32Ne×75D 低弹丝 交织")
        self.assertEqual(len(res.spans), 2)
        self.assertEqual(len(res.composite_groups), 0)
        res_text = self.service.parse("40S + 涤纶 70D")
        self.assertEqual(len(res_text.composite_groups), 0)

    def test_fullwidth_plus_nfkc_grouping_preserves_raw_offsets(self) -> None:
        """Fullwidth ＋ and NBSP joiners normalize to `+` while group offsets stay raw-exact."""
        raw = "４０Ｓ／２ ＋ １５０Ｄ 精疏棉"
        res = self.service.parse(raw)
        self.assertEqual(len(res.composite_groups), 1)
        group = res.composite_groups[0]
        self.assertTrue(group.is_valid)
        self.assertEqual(
            raw[group.raw_start : group.raw_end],
            "４０Ｓ／２ ＋ １５０Ｄ",
        )
        self.assertAlmostEqual(group.total_tex, (590.5 / 40.0) * 2.0 + 150.0 / 9.0, places=4)
        self.assertTrue(self.service.verify_span_slices(res))
        self.assertTrue(self.service.verify_group_slices(res))

    def test_three_segment_core_spun_group(self) -> None:
        res = self.service.parse("40S+70D+20D 包芯复丝")
        self.assertEqual(len(res.spans), 3)
        self.assertEqual(len(res.composite_groups), 1)
        group = res.composite_groups[0]
        self.assertEqual(group.member_indices, (0, 1, 2))
        expected = 590.5 / 40.0 + 70.0 / 9.0 + 20.0 / 9.0
        self.assertAlmostEqual(group.total_tex, expected, places=4)
        self.assertEqual(group.canonical_label, "40Ne+70D+20D")

    def test_invalid_member_marks_group_invalid_and_yields_to_member_labels(self) -> None:
        res = self.service.parse("0Ne+70D 异常包芯")
        self.assertEqual(len(res.composite_groups), 1)
        group = res.composite_groups[0]
        self.assertFalse(group.is_valid)
        self.assertAlmostEqual(group.total_tex, 70.0 / 9.0, places=4)
        # Invalid group does not emit a merged label; the valid member stays visible alone.
        self.assertEqual(res.count_spec_labels(), ("70D",))
        self.assertEqual(len(res.valid_composite_groups), 0)


class TestFiberLinkedRecount(unittest.TestCase):
    """Fiber-linked recount: Ne basis follows merged composition; offsets never move."""

    def setUp(self) -> None:
        self.service = CountParserService(
            {
                "count_conversion": {
                    "ne_to_tex_factor": 590.5,
                    "nm_to_tex_factor": 1000.0,
                    "denier_to_tex_divisor": 9.0,
                    "min_reasonable_tex": 1.0,
                    "max_reasonable_tex": 2500.0,
                    "fiber_ne_basis": {"C": 590.5, "L": 1653.5},
                }
            }
        )

    def test_recount_switches_ne_basis_with_fiber_weights(self) -> None:
        raw = "亚麻55% 棉45% 21S 色纺"
        res = self.service.parse(raw)
        self.assertAlmostEqual(res.spans[0].single_tex, 590.5 / 21.0, places=4)

        rec = self.service.recount_with_fiber_basis(res, {"L": 0.55, "C": 0.45}, "ratio")
        effective = 0.55 * 1653.5 + 0.45 * 590.5
        self.assertAlmostEqual(effective, 1175.15, places=4)
        recounted_span = rec.spans[0]
        self.assertAlmostEqual(recounted_span.single_tex, effective / 21.0, places=4)
        self.assertAlmostEqual(recounted_span.resultant_tex, effective / 21.0, places=4)
        # Completion must not move positions: offsets and surface are byte-identical.
        self.assertEqual(
            (recounted_span.raw_start, recounted_span.raw_end, recounted_span.raw_surface),
            (res.spans[0].raw_start, res.spans[0].raw_end, res.spans[0].raw_surface),
        )
        self.assertTrue(self.service.verify_span_slices(rec))
        meta = rec.meta["fiber_recount"]
        self.assertEqual(meta["weight_mode"], "ratio")
        self.assertTrue(meta["basis_switched"])
        self.assertAlmostEqual(meta["effective_ne_factor"], effective, places=4)
        self.assertEqual(len(meta["span_adjustments"]), 1)
        adj = meta["span_adjustments"][0]
        self.assertEqual(raw[adj["raw_start"] : adj["raw_end"]], adj["raw_surface"])
        self.assertAlmostEqual(adj["original_resultant_tex"], 590.5 / 21.0, places=3)
        self.assertNotIn("RECOUNT_EQUAL_WEIGHT_FALLBACK", rec.anomalies)

    def test_recount_equal_weight_fallback_flags_missing_ratios(self) -> None:
        res = self.service.parse("亚麻 棉 21S 三元混纺缺比例")
        rec = self.service.recount_with_fiber_basis(res, {"L": 0.5, "C": 0.5}, "equal_fallback")
        meta = rec.meta["fiber_recount"]
        self.assertEqual(meta["weight_mode"], "equal_fallback")
        self.assertAlmostEqual(meta["effective_ne_factor"], 0.5 * 1653.5 + 0.5 * 590.5, places=4)
        self.assertIn("RECOUNT_EQUAL_WEIGHT_FALLBACK", rec.anomalies)
        self.assertTrue(self.service.verify_span_slices(rec))

    def test_recount_identity_without_fiber_weights(self) -> None:
        res = self.service.parse("32S 纯棉 活性染")
        rec = self.service.recount_with_fiber_basis(res, {}, "ratio")
        self.assertEqual(rec.meta["fiber_recount"]["weight_mode"], "default")
        self.assertFalse(rec.meta["fiber_recount"]["basis_switched"])
        self.assertAlmostEqual(rec.spans[0].resultant_tex, res.spans[0].resultant_tex, places=6)
        self.assertEqual(rec.meta["fiber_recount"]["span_adjustments"], [])

    def test_recount_rebuilds_group_total_and_never_resurrects_invalid_spans(self) -> None:
        raw = "21S+70D 包芯"
        res = self.service.parse(raw)
        rec = self.service.recount_with_fiber_basis(res, {"L": 1.0}, "ratio")
        group = rec.composite_groups[0]
        expected = 1653.5 / 21.0 + 70.0 / 9.0
        self.assertAlmostEqual(group.total_tex, expected, places=4)
        self.assertTrue(group.is_valid)
        self.assertTrue(self.service.verify_group_slices(rec))
        self.assertAlmostEqual(rec.tex_summary()[0], expected, places=4)

        dirty = self.service.parse("0Ne+70D 异常")
        rec_dirty = self.service.recount_with_fiber_basis(dirty, {"L": 1.0}, "ratio")
        self.assertFalse(rec_dirty.spans[0].is_valid)
        self.assertEqual(rec_dirty.spans[0].anomaly_code, "ZERO_OR_NEGATIVE_COUNT")
        self.assertFalse(rec_dirty.composite_groups[0].is_valid)


if __name__ == "__main__":
    unittest.main()
