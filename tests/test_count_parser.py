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


if __name__ == "__main__":
    unittest.main()
