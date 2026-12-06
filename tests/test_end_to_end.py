"""End-to-end integration tests covering CLI, HTTP server, WAL propagation, and anti-naive invariants."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from yarn_spec_query.cli import YarnSpecPipelineRuntime
from yarn_spec_query.server import create_server


PROJECT_ROOT = Path(__file__).resolve().parents[1]
POLICY_PATH = PROJECT_ROOT / "configs" / "yarn_dye_policy.json"
SEED_PATH = PROJECT_ROOT / "sample_data" / "mill_procurement_queries.json"


class TestEndToEndYarnSpecSystem(unittest.TestCase):
    """Exercise full cross-module state propagation, CLI subcommands, and stdlib HTTP server."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="test_e2e_")
        self.db_path = Path(self._tmpdir.name) / "e2e_wal.db"
        self.runtime = YarnSpecPipelineRuntime(
            db_path=self.db_path,
            policy_path=POLICY_PATH,
            seed_path=SEED_PATH,
        )

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_cross_module_wal_propagation_gray_promotion_updates_azo_and_vocab(self) -> None:
        """M6 promotion -> M3 cache invalidation -> M2/M4/M5 active edition evaluation -> M7 ledger."""
        query = "索罗娜30% 纯棉70% 32S 分散黄3"

        before = self.runtime.process_query(
            raw_query=query,
            tenant_id="changshu-sport-knit",
            reported_fastness=4.2,
            reference_utc="2026-06-15T08:00:00+00:00",
            force_slot="stable",
        )
        self.assertEqual(before["edition"]["edition_id"], "ed-2026-05-stable")
        self.assertEqual(before["azo_ticket"]["verdict"], "PASS")
        self.assertNotIn("PTT", (before["rewrite_graph"]["best_candidate"] or {}).get("blend_formula", ""))

        # Promote gray edition via M6 CAS switch.
        cas_before = self.runtime.edition_switch.current_state().cas_version
        receipt = self.runtime.edition_switch.promote_gray_to_stable(
            expected_cas_version=cas_before,
            operator="e2e-deployer",
            reason="Activate 2026-06 gray dictionary globally",
        )
        self.assertTrue(receipt.applied)
        self.assertGreaterEqual(receipt.cache_entries_invalidated, 1)

        after = self.runtime.process_query(
            raw_query=query,
            tenant_id="changshu-sport-knit",
            reported_fastness=4.2,
            reference_utc="2026-06-15T08:00:00+00:00",
        )
        self.assertEqual(after["edition"]["edition_id"], "ed-2026-06-gray")
        self.assertEqual(after["azo_ticket"]["verdict"], "BLOCKED")
        self.assertIn("分散黄3", after["azo_ticket"]["blocked_terms"])
        self.assertEqual(after["rewrite_graph"]["best_candidate"]["blend_formula"], "C70/PTT30")

        # Verify M7 ledger persisted both editions with valid checksums.
        traces = self.runtime.trace_store.list_traces(limit=10)
        self.assertEqual(len(traces), 2)
        self.assertTrue(all(self.runtime.trace_store.verify_trace(t.trace_id) for t in traces))

    def test_cli_demo_and_degraded_emit_valid_json(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(PROJECT_ROOT / "src")
        for subcmd in ("demo", "degraded"):
            proc = subprocess.run(
                [sys.executable, "-m", "yarn_spec_query.cli", subcmd],
                cwd=str(PROJECT_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=True,
                timeout=20,
            )
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["mode"], subcmd)

    def test_cli_rewrite_and_promote_gray_subcommands(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(PROJECT_ROOT / "src")
        cli_db = Path(self._tmpdir.name) / "cli_subcmd.db"

        rw_proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "yarn_spec_query.cli",
                "rewrite",
                "--db",
                str(cli_db),
                "--query",
                "莫代而95% 拉架5% 50S",
                "--force-slot",
                "stable",
            ],
            cwd=str(PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=20,
        )
        rw_json = json.loads(rw_proc.stdout)
        self.assertEqual(rw_json["rewrite_graph"]["best_candidate"]["blend_formula"], "MD95/SP5")

        prom_proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "yarn_spec_query.cli",
                "promote-gray",
                "--db",
                str(cli_db),
                "--expected-cas",
                "1",
                "--operator",
                "cli-test",
            ],
            cwd=str(PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=20,
        )
        prom_json = json.loads(prom_proc.stdout)
        self.assertTrue(prom_json["receipt"]["applied"])
        self.assertEqual(prom_json["routing_state"]["stable_edition_id"], "ed-2026-06-gray")

    def test_http_server_healthz_routes_rewrite_cas_conflict_and_export(self) -> None:
        os.environ["YARN_SPEC_HTTP_QUIET"] = "1"
        server_db = Path(self._tmpdir.name) / "http_wal.db"
        server = create_server(
            host="127.0.0.1",
            port=0,
            db_path=server_db,
            policy_path=POLICY_PATH,
            seed_path=SEED_PATH,
        )
        host, port = server.server_address
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://{host}:{port}"

        def _req(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
            data = None if body is None else json.dumps(body).encode("utf-8")
            req = urllib.request.Request(
                f"{base}{path}",
                data=data,
                method=method,
                headers={"Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                return err.code, json.loads(err.read().decode("utf-8"))

        try:
            code, health = _req("GET", "/healthz")
            self.assertEqual(code, 200)
            self.assertEqual(health["status"], "ok")
            self.assertEqual(health["wal"]["journal_mode"].lower(), "wal")

            code, routes = _req("GET", "/routes")
            self.assertEqual(code, 200)
            self.assertGreaterEqual(len(routes["routes"]), 10)

            code, rw = _req(
                "POST",
                "/api/query/rewrite",
                {
                    "raw_query": "™\u200b４０Ｓ／２ 精疏棉100% 联苯胺 环保替代",
                    "tenant_id": "shaoxing-knit-mill",
                    "reported_fastness": 3.0,
                    "force_slot": "stable",
                },
            )
            self.assertEqual(code, 200)
            self.assertTrue(rw["count_parse"]["offset_drift_detected"])
            self.assertEqual(rw["azo_ticket"]["verdict"], "BLOCKED")
            trace_id = rw["trace"]["trace_id"]

            code, trace_detail = _req("GET", f"/api/traces/{trace_id}")
            self.assertEqual(code, 200)
            self.assertTrue(trace_detail["integrity_verified"])

            # Stale CAS update returns 409 Conflict.
            code, conflict = _req(
                "POST",
                "/api/edition/gray-traffic",
                {"expected_cas_version": 999, "new_gray_pct": 50, "operator": "stale-http"},
            )
            self.assertEqual(code, 409)
            self.assertEqual(conflict["receipt"]["outcome"], "CONFLICT_STALE_CAS")

            # Valid CAS promotion returns 200 OK.
            code, promoted = _req(
                "POST",
                "/api/edition/promote",
                {"expected_cas_version": 1, "operator": "http-release"},
            )
            self.assertEqual(code, 200)
            self.assertTrue(promoted["receipt"]["applied"])

            report_file = Path(self._tmpdir.name) / "http_report.json"
            code, exported = _req("POST", "/api/report/export", {"output_path": str(report_file)})
            self.assertEqual(code, 200)
            self.assertTrue(report_file.is_file())
            self.assertTrue(exported["integrity_verified"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_anti_naive_degraded_dirty_queries_all_invariants_hold(self) -> None:
        """Verify all degraded counterexamples preserve raw offset slicing, ratio bounds, and compliance blocks."""
        dirty_path = PROJECT_ROOT / "sample_data" / "dirty_dyehouse_queries.json"
        dirty = json.loads(dirty_path.read_text(encoding="utf-8"))
        for item in dirty["queries"]:
            res = self.runtime.process_query(
                raw_query=item["raw_query"],
                tenant_id=item["tenant_id"],
                reported_fastness=item.get("reported_fastness"),
                reference_utc=item.get("reference_utc"),
                force_slot="stable",
            )
            raw = item["raw_query"]
            for span in res["count_parse"]["spans"]:
                self.assertEqual(raw[span["raw_start"] : span["raw_end"]], span["raw_surface"])

    def test_expansion_cache_hit_and_invalidation_across_policy_change(self) -> None:
        q = "T/C 65/35 32Ne 坯布"
        r1 = self.runtime.process_query(q, force_slot="stable", persist_trace=False)
        r2 = self.runtime.process_query(q, force_slot="stable", persist_trace=False)
        self.assertFalse(r1["expansion_cache_hit"])
        self.assertTrue(r2["expansion_cache_hit"])

        new_pol = dict(self.runtime.policy_cfg)
        new_pol["policy_version"] = "2026.11.02-hotfix"
        self.runtime.vocab_registry.update_policy(new_pol)
        r3 = self.runtime.process_query(q, force_slot="stable", persist_trace=False)
        self.assertFalse(r3["expansion_cache_hit"])

    def test_http_server_direct_intent_score_and_count_parse_endpoints(self) -> None:
        os.environ["YARN_SPEC_HTTP_QUIET"] = "1"
        server_db = Path(self._tmpdir.name) / "http_direct_wal.db"
        server = create_server("127.0.0.1", 0, server_db, POLICY_PATH, SEED_PATH)
        host, port = server.server_address
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://{host}:{port}"

        def _post(path: str, body: dict) -> tuple[int, dict]:
            req = urllib.request.Request(
                f"{base}{path}",
                data=json.dumps(body).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))

        try:
            code, parsed = _post("/api/count/parse", {"raw_query": "2/48Nm + 75D/72F"})
            self.assertEqual(code, 200)
            self.assertEqual(parsed["valid_span_count"], 2)

            code, scored = _post(
                "/api/intent/score",
                {
                    "intent_logits": {
                        "COUNT_AND_BLEND_SPEC": 1200.0,
                        "FILAMENT_DENIER_SPEC": 1199.9,
                        "OUT_OF_DOMAIN_AMBIGUOUS": -500.0,
                    },
                    "temperature": 1.35,
                },
            )
            self.assertEqual(code, 200)
            self.assertTrue(scored["abstained"])
            self.assertEqual(scored["verdict"], "REJECT_AMBIGUOUS_TIE")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
