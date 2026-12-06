"""Unit tests for M7 textile_trace_store covering WAL persistence, integrity checksums, and atomic JSON export."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from yarn_spec_query.azo_ban_filter import AzoBanFilterService
from yarn_spec_query.blend_intent_scorer import BlendIntentScorerService
from yarn_spec_query.core.dye_wal_db import DyeWalDatabase, seed_editions_from_payload
from yarn_spec_query.count_parser import CountParserService
from yarn_spec_query.dye_vocab_registry import DyeVocabRegistryService
from yarn_spec_query.fiber_blend_canon import FiberBlendCanonService
from yarn_spec_query.gray_edition_switch import GrayEditionSwitchService
from yarn_spec_query.textile_trace_store import TextileTraceStoreService


SEED_PATH = Path(__file__).resolve().parents[1] / "sample_data" / "mill_procurement_queries.json"


class TestTextileTraceStore(unittest.TestCase):
    """Verify persistent WAL trace ledger, tamper detection, filtering, and atomic report export."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="test_m7_")
        self.db_path = Path(self._tmpdir.name) / "trace_wal.db"
        self.db = DyeWalDatabase(self.db_path)
        seed_payload = json.loads(SEED_PATH.read_text(encoding="utf-8"))
        seed_editions_from_payload(self.db, seed_payload)
        self.policy = {
            "count_conversion": {"ne_to_tex_factor": 590.5},
            "blend_rewrite": {"beam_width": 6, "max_edit_cost": 2.4},
            "azo_compliance": {"default_reference_utc": "2026-06-15T08:00:00+00:00"},
            "intent_calibration": {"temperature": 1.35, "min_confidence": 0.56, "min_margin": 0.12},
        }
        self.parser = CountParserService(self.policy)
        self.registry = DyeVocabRegistryService(self.db, self.policy)
        self.canon = FiberBlendCanonService(self.policy)
        self.azo = AzoBanFilterService(self.policy)
        self.scorer = BlendIntentScorerService(self.policy)
        self.switcher = GrayEditionSwitchService(self.db, self.registry, self.policy)
        self.store = TextileTraceStoreService(self.db)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _run_and_store(
        self,
        query: str,
        tenant: str = "shaoxing-knit-mill",
        force_slot: str = "stable",
        fastness: float | None = 4.0,
    ) -> str:
        routing = self.switcher.resolve_edition(tenant, query, force_slot=force_slot)
        snap = self.registry.get_edition_snapshot(routing.edition_id)
        parsed = self.parser.parse(query)
        graph = self.canon.canonicalize(parsed, snap)
        ticket = self.azo.inspect(parsed.normalized_text, snap, "2026-06-15T08:00:00+00:00", fastness)
        intent = self.scorer.score_query(parsed, graph, snap, azo_blocked=ticket.blocked)
        rec = self.store.record_pipeline_trace(tenant, parsed, graph, ticket, intent, snap, routing)
        return rec.trace_id

    def test_record_and_fetch_roundtrip_with_integrity_check(self) -> None:
        trace_id = self._run_and_store("JC40S/2 精疏棉 活性染")
        fetched = self.store.get_trace(trace_id)
        self.assertIsNotNone(fetched)
        assert fetched is not None
        self.assertEqual(fetched.edition_id, "ed-2026-05-stable")
        self.assertTrue(self.store.verify_trace(trace_id))

    def test_tamper_detection_fails_checksum_when_db_row_modified(self) -> None:
        trace_id = self._run_and_store("T/C 65/35 32Ne 坯布")
        self.assertTrue(self.store.verify_trace(trace_id))
        with self.db.immediate_transaction() as conn:
            conn.execute(
                "UPDATE query_trace_ledger SET raw_query = 'TAMPERED' WHERE trace_id = ?",
                (trace_id,),
            )
        self.assertFalse(self.store.verify_trace(trace_id))

    def test_degraded_and_blocked_flags_persisted_accurately(self) -> None:
        trace_id = self._run_and_store("40S 联苯胺 环保替代 精疏棉80% 人棉40%", fastness=2.5)
        rec = self.store.get_trace(trace_id)
        assert rec is not None
        self.assertIn("AZO_DYE_HARD_BLOCKED", rec.degraded_flags)
        self.assertIn("COLORFASTNESS_BELOW_THRESHOLD", rec.degraded_flags)
        self.assertTrue(any(f.startswith("RATIO_SUM_OUT_OF_RANGE:") for f in rec.degraded_flags))

    def test_filter_traces_by_edition_and_tenant(self) -> None:
        self._run_and_store("JC40S/2 精疏棉", tenant="mill-a", force_slot="stable")
        self._run_and_store("索罗娜30% 纯棉70% 32S 分散黄3", tenant="mill-b", force_slot="gray")

        gray_traces = self.store.list_traces(edition_id="ed-2026-06-gray")
        self.assertEqual(len(gray_traces), 1)
        self.assertEqual(gray_traces[0].tenant_id, "mill-b")

        mill_a_traces = self.store.list_traces(tenant_id="mill-a")
        self.assertEqual(len(mill_a_traces), 1)
        self.assertEqual(mill_a_traces[0].edition_id, "ed-2026-05-stable")

    def test_ledger_summary_aggregates_blocks_abstentions_and_editions(self) -> None:
        self._run_and_store("JC40S/2 纯棉100%", force_slot="stable")
        self._run_and_store("直接黑38 40S 纯棉100%", force_slot="stable")
        self._run_and_store("??? 未知词", force_slot="gray", fastness=None)

        summary = self.store.summarize()
        self.assertEqual(summary.total_traces, 3)
        self.assertEqual(summary.blocked_count, 1)
        self.assertGreaterEqual(summary.abstained_count, 1)
        self.assertEqual(summary.blocked_dye_terms.get("直接黑38"), 1)
        self.assertEqual(summary.edition_counts.get("ed-2026-05-stable"), 2)
        self.assertEqual(summary.edition_counts.get("ed-2026-06-gray"), 1)

    def test_atomic_json_report_export_leaves_no_temp_files(self) -> None:
        self._run_and_store("T/C 65/35 32Ne 坯布")
        self._run_and_store("联苯胺 32S 纯棉")
        out_path = Path(self._tmpdir.name) / "reports" / "ledger_out.json"
        receipt = self.store.export_report(out_path)

        self.assertTrue(out_path.is_file())
        self.assertTrue(receipt.integrity_verified)
        self.assertEqual(receipt.trace_count, 2)
        loaded = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(loaded["report_schema"], "yarn_spec_trace_report.v1")
        self.assertEqual(loaded["report_sha256"], receipt.report_sha256)
        self.assertEqual(len(loaded["traces"]), 2)
        leftover_tmps = list(out_path.parent.glob("*.tmp"))
        self.assertEqual(leftover_tmps, [])

    def test_compact_audit_view_and_missing_trace_lookup(self) -> None:
        tid = self._run_and_store("2/48Nm 羊毛70% 锦纶30%")
        rec = self.store.get_trace(tid)
        assert rec is not None
        view = self.store.to_compact_audit_view(rec)
        self.assertEqual(view["trace_id"], tid)
        self.assertEqual(view["blend_formula"], "W70/N30")
        self.assertIsNone(self.store.get_trace("TR-NONEXISTENT"))
        self.assertFalse(self.store.verify_trace("TR-NONEXISTENT"))


if __name__ == "__main__":
    unittest.main()
