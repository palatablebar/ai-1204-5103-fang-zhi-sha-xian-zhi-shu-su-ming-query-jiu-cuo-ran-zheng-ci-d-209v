"""Command-line interface and end-to-end pipeline orchestrator for yarn_spec_query."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from yarn_spec_query.azo_ban_filter import AzoBanFilterService
from yarn_spec_query.blend_intent_scorer import BlendIntentScorerService
from yarn_spec_query.core.dye_wal_db import (
    DyeWalDatabase,
    load_policy_bundle,
    seed_editions_from_payload,
)
from yarn_spec_query.count_parser import CountParserService
from yarn_spec_query.dye_vocab_registry import DyeVocabRegistryService
from yarn_spec_query.fiber_blend_canon import FiberBlendCanonService
from yarn_spec_query.gray_edition_switch import GrayEditionSwitchService
from yarn_spec_query.textile_trace_store import TextileTraceStoreService


def _default_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _default_policy_path() -> Path:
    env_val = os.environ.get("YARN_SPEC_POLICY_PATH")
    if env_val:
        return Path(env_val)
    return _default_project_root() / "configs" / "yarn_dye_policy.json"


def _default_seed_path() -> Path:
    return _default_project_root() / "sample_data" / "mill_procurement_queries.json"


def _default_dirty_path() -> Path:
    return _default_project_root() / "sample_data" / "dirty_dyehouse_queries.json"


class YarnSpecPipelineRuntime:
    """Wires M1..M7 over a single SQLite WAL database and policy digest."""

    def __init__(
        self,
        db_path: str | Path,
        policy_path: str | Path | None = None,
        seed_path: str | Path | None = None,
    ) -> None:
        self.policy_path = Path(policy_path) if policy_path else _default_policy_path()
        self.policy_cfg, self.policy_digest = load_policy_bundle(self.policy_path)
        self.db = DyeWalDatabase(db_path)

        if seed_path is not None and Path(seed_path).is_file():
            payload = json.loads(Path(seed_path).read_text(encoding="utf-8"))
            seed_editions_from_payload(self.db, payload)

        self.count_parser = CountParserService(self.policy_cfg)
        self.vocab_registry = DyeVocabRegistryService(
            db=self.db,
            policy_cfg=self.policy_cfg,
            policy_digest=self.policy_digest,
        )
        self.blend_canon = FiberBlendCanonService(self.policy_cfg)
        self.azo_filter = AzoBanFilterService(self.policy_cfg)
        self.intent_scorer = BlendIntentScorerService(self.policy_cfg)
        self.edition_switch = GrayEditionSwitchService(
            db=self.db,
            vocab_registry=self.vocab_registry,
            policy_cfg=self.policy_cfg,
        )
        self.trace_store = TextileTraceStoreService(self.db)

    def ensure_seeded(self, seed_path: str | Path | None = None) -> None:
        """Seed baseline editions if the database has no routing state yet."""
        if not self.vocab_registry.list_editions():
            path = Path(seed_path) if seed_path else _default_seed_path()
            payload = json.loads(path.read_text(encoding="utf-8"))
            seed_editions_from_payload(self.db, payload)

    def process_query(
        self,
        raw_query: str,
        tenant_id: str = "shaoxing-knit-mill",
        reported_fastness: float | None = None,
        reference_utc: str | None = None,
        force_slot: str | None = None,
        persist_trace: bool = True,
    ) -> dict[str, Any]:
        """Run full M6 -> M3 -> M1 -> M2 -> M4 -> M5 -> M7 pipeline for a single query."""
        routing = self.edition_switch.resolve_edition(
            tenant_id=tenant_id,
            query_key=raw_query,
            force_slot=force_slot,
        )
        snapshot = self.vocab_registry.get_edition_snapshot(routing.edition_id)
        count_result = self.count_parser.parse(raw_query)

        rewrite_graph, cache_hit = self.vocab_registry.cached_expansion(
            snapshot=snapshot,
            cache_token=f"rewrite:{count_result.normalized_text}",
            compute_fn=lambda: self.blend_canon.canonicalize(count_result, snapshot),
        )

        # Fiber-linked recount: re-base Ne conversions on the merged composition. Bound to the
        # snapshot composite digest so any fiber-feature update (edition payload or policy
        # digest drift) invalidates stale conversions. The token keys on the RAW query because
        # recounted spans carry raw offsets that differ across raw variants of one normalized
        # text. Only numeric fields are recomputed — raw offsets are structurally preserved.
        fiber_weights, weight_mode = self.blend_canon.derive_fiber_weights(rewrite_graph)
        recounted_result, recount_cache_hit = self.vocab_registry.cached_expansion(
            snapshot=snapshot,
            cache_token=f"recount:{raw_query}",
            compute_fn=lambda: self.count_parser.recount_with_fiber_basis(
                count_result, fiber_weights, weight_mode
            ),
        )

        azo_ticket = self.azo_filter.inspect(
            normalized_query=count_result.normalized_text,
            snapshot=snapshot,
            reference_utc_iso=reference_utc,
            reported_fastness=reported_fastness,
        )
        intent_decision = self.intent_scorer.score_query(
            count_result=recounted_result,
            rewrite_graph=rewrite_graph,
            snapshot=snapshot,
            azo_blocked=azo_ticket.blocked,
        )

        trace_dict: dict[str, Any] | None = None
        if persist_trace:
            record = self.trace_store.record_pipeline_trace(
                tenant_id=tenant_id,
                count_result=recounted_result,
                rewrite_graph=rewrite_graph,
                azo_ticket=azo_ticket,
                intent_decision=intent_decision,
                snapshot=snapshot,
                routing=routing,
            )
            trace_dict = self.trace_store.to_compact_audit_view(record)

        return {
            "routing": routing.to_dict(),
            "edition": snapshot.to_summary_dict(),
            "expansion_cache_hit": cache_hit,
            "recount_cache_hit": recount_cache_hit,
            "count_parse": count_result.to_dict(),
            "count_recount": recounted_result.to_dict(),
            "fiber_recount": recounted_result.meta.get("fiber_recount"),
            "rewrite_graph": rewrite_graph.to_dict(),
            "azo_ticket": azo_ticket.to_dict(),
            "intent_decision": intent_decision.to_dict(),
            "trace": trace_dict,
        }

    def health_summary(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "yarn_spec_query",
            "policy_digest": self.policy_digest,
            "wal": self.db.wal_mode_status(),
            "routing": self.edition_switch.current_state().to_dict(),
            "cache": self.vocab_registry.telemetry().to_dict(),
            "modules": {
                "count_parser": self.count_parser.stats(),
                "fiber_blend_canon": self.blend_canon.stats(),
                "azo_ban_filter": self.azo_filter.stats(),
                "blend_intent_scorer": self.intent_scorer.stats(),
            },
        }


def _run_demo(args: argparse.Namespace) -> dict[str, Any]:
    seed_path = Path(args.seed) if args.seed else _default_seed_path()
    seed_data = json.loads(seed_path.read_text(encoding="utf-8"))

    with tempfile.TemporaryDirectory(prefix="yarn_demo_") as tmpdir:
        db_path = Path(args.db) if args.db else Path(tmpdir) / "demo_wal.db"
        runtime = YarnSpecPipelineRuntime(
            db_path=db_path,
            policy_path=args.policy,
            seed_path=seed_path,
        )
        initial_state = runtime.edition_switch.current_state()
        pre_promotion_results = []
        for item in seed_data.get("queries") or []:
            pre_promotion_results.append(
                runtime.process_query(
                    raw_query=str(item["raw_query"]),
                    tenant_id=str(item.get("tenant_id", "shaoxing-knit-mill")),
                    reported_fastness=item.get("reported_fastness"),
                    reference_utc=item.get("reference_utc"),
                    force_slot="stable",
                )
            )

        # Demonstrate CAS promotion of gray edition -> stable and cache invalidation propagation.
        promotion_receipt = runtime.edition_switch.promote_gray_to_stable(
            expected_cas_version=initial_state.cas_version,
            operator="cli-demo-release",
            reason="Canary verified; promoting gray dye dictionary to stable",
        )
        stale_rejection = runtime.edition_switch.set_gray_traffic(
            expected_cas_version=initial_state.cas_version,
            new_gray_pct=50,
            operator="stale-worker",
            reason="Simulated stale CAS write after promotion",
        )
        post_promotion_canary = runtime.process_query(
            raw_query="索罗娜30% 纯棉70% 32S 分散黄3 荧光黄",
            tenant_id="changshu-sport-knit",
            reported_fastness=4.0,
            reference_utc="2026-06-15T08:00:00+00:00",
        )
        summary = runtime.trace_store.summarize()
        report_receipt = None
        if args.report:
            report_receipt = runtime.trace_store.export_report(args.report).to_dict()

        return {
            "mode": "demo",
            "initial_routing": initial_state.to_dict(),
            "pre_promotion_count": len(pre_promotion_results),
            "pre_promotion_samples": [
                {
                    "raw_query": res["count_parse"]["raw_query"],
                    "edition_id": res["edition"]["edition_id"],
                    "canonical_query": (res["rewrite_graph"]["best_candidate"] or {}).get("canonical_query"),
                    "azo_verdict": res["azo_ticket"]["verdict"],
                    "intent_verdict": res["intent_decision"]["verdict"],
                }
                for res in pre_promotion_results
            ],
            "promotion_receipt": promotion_receipt.to_dict(),
            "stale_cas_rejection": stale_rejection.to_dict(),
            "post_promotion_query": {
                "edition_id": post_promotion_canary["edition"]["edition_id"],
                "canonical_query": (post_promotion_canary["rewrite_graph"]["best_candidate"] or {}).get(
                    "canonical_query"
                ),
                "azo_verdict": post_promotion_canary["azo_ticket"]["verdict"],
                "blocked_terms": post_promotion_canary["azo_ticket"]["blocked_terms"],
            },
            "cache_telemetry": runtime.vocab_registry.telemetry().to_dict(),
            "ledger_summary": summary.to_dict(),
            "report_receipt": report_receipt,
        }


def _run_degraded(args: argparse.Namespace) -> dict[str, Any]:
    seed_path = Path(args.seed) if args.seed else _default_seed_path()
    dirty_path = Path(args.dirty_data) if args.dirty_data else _default_dirty_path()
    dirty_payload = json.loads(dirty_path.read_text(encoding="utf-8"))

    with tempfile.TemporaryDirectory(prefix="yarn_degraded_") as tmpdir:
        db_path = Path(args.db) if args.db else Path(tmpdir) / "degraded_wal.db"
        runtime = YarnSpecPipelineRuntime(
            db_path=db_path,
            policy_path=args.policy,
            seed_path=seed_path,
        )
        outcomes = []
        for item in dirty_payload.get("queries") or []:
            res = runtime.process_query(
                raw_query=str(item["raw_query"]),
                tenant_id=str(item.get("tenant_id", "dyehouse-qa")),
                reported_fastness=item.get("reported_fastness"),
                reference_utc=item.get("reference_utc"),
                force_slot="stable",
            )
            outcomes.append(
                {
                    "query_id": item.get("query_id"),
                    "raw_query": res["count_parse"]["raw_query"],
                    "offset_drift_repaired": res["count_parse"]["offset_drift_detected"],
                    "count_anomalies": res["count_parse"]["anomalies"],
                    "blend_degraded_flags": res["rewrite_graph"]["degraded_flags"],
                    "azo_verdict": res["azo_ticket"]["verdict"],
                    "azo_audit_notes": res["azo_ticket"]["audit_notes"],
                    "intent_verdict": res["intent_decision"]["verdict"],
                    "abstained": res["intent_decision"]["abstained"],
                    "trace_flags": (res["trace"] or {}).get("degraded_flags", []),
                }
            )

        extreme_logits_decision = runtime.intent_scorer.score_raw_logits(
            {
                "COUNT_AND_BLEND_SPEC": 1450.0,
                "FILAMENT_DENIER_SPEC": 1448.5,
                "PURE_FIBER_STAPLE_SPEC": -1200.0,
                "DYE_PROCESS_COMPLIANCE_QUERY": -1350.0,
                "OUT_OF_DOMAIN_AMBIGUOUS": -1400.0,
            },
            temperature=1.35,
            edition_id="numeric-stress",
        )
        return {
            "mode": "degraded",
            "scenario": dirty_payload.get("scenario"),
            "query_count": len(outcomes),
            "outcomes": outcomes,
            "extreme_logits_check": {
                "verdict": extreme_logits_decision.verdict.value,
                "confidence": round(extreme_logits_decision.confidence, 6),
                "logsumexp_value": round(extreme_logits_decision.logsumexp_value, 4),
            },
            "ledger_summary": runtime.trace_store.summarize().to_dict(),
        }


def _run_rewrite(args: argparse.Namespace) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="yarn_rewrite_") as tmpdir:
        db_path = Path(args.db) if args.db else Path(tmpdir) / "rewrite_wal.db"
        runtime = YarnSpecPipelineRuntime(
            db_path=db_path,
            policy_path=args.policy,
            seed_path=args.seed or _default_seed_path(),
        )
        runtime.ensure_seeded(args.seed)
        return runtime.process_query(
            raw_query=args.query,
            tenant_id=args.tenant,
            reported_fastness=args.fastness,
            reference_utc=args.reference_utc,
            force_slot=args.force_slot,
        )


def _run_promote_gray(args: argparse.Namespace) -> dict[str, Any]:
    runtime = YarnSpecPipelineRuntime(
        db_path=args.db,
        policy_path=args.policy,
        seed_path=args.seed,
    )
    runtime.ensure_seeded(args.seed)
    receipt = runtime.edition_switch.promote_gray_to_stable(
        expected_cas_version=args.expected_cas,
        operator=args.operator,
        reason=args.reason,
        bypass_canary_check=args.bypass_canary,
    )
    return {
        "receipt": receipt.to_dict(),
        "routing_state": runtime.edition_switch.current_state().to_dict(),
        "cache_telemetry": runtime.vocab_registry.telemetry().to_dict(),
    }


def _run_export_report(args: argparse.Namespace) -> dict[str, Any]:
    runtime = YarnSpecPipelineRuntime(db_path=args.db, policy_path=args.policy)
    receipt = runtime.trace_store.export_report(
        output_path=args.output,
        limit=args.limit,
        edition_id=args.edition_id,
    )
    return receipt.to_dict()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="yarn-spec-query",
        description="Textile yarn count query correction, azo compliance, and gray dictionary CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run standard textile procurement queries and gray promotion.")
    p_demo.add_argument("--db", help="Optional SQLite WAL path (defaults to temporary isolated DB).")
    p_demo.add_argument("--policy", help="Path to yarn_dye_policy.json.")
    p_demo.add_argument("--seed", help="Path to normal seed JSON.")
    p_demo.add_argument("--report", help="Optional output path for atomic JSON trace report.")

    p_deg = sub.add_parser("degraded", help="Run dirty/degraded dyehouse queries verifying safety gates.")
    p_deg.add_argument("--db", help="Optional SQLite WAL path (defaults to temporary isolated DB).")
    p_deg.add_argument("--policy", help="Path to yarn_dye_policy.json.")
    p_deg.add_argument("--seed", help="Path to normal seed JSON.")
    p_deg.add_argument("--dirty-data", help="Path to dirty_dyehouse_queries.json.")

    p_rw = sub.add_parser("rewrite", help="Parse, canonicalize, filter, and score a single query.")
    p_rw.add_argument("--query", required=True, help="Raw textile procurement search string.")
    p_rw.add_argument("--tenant", default="shaoxing-knit-mill", help="Tenant identifier for gray bucketing.")
    p_rw.add_argument("--fastness", type=float, default=None, help="Optional colorfastness grade (1.0-5.0).")
    p_rw.add_argument("--reference-utc", default=None, help="ISO-8601 UTC timestamp for rule window checks.")
    p_rw.add_argument("--force-slot", choices=["stable", "gray"], default=None)
    p_rw.add_argument("--db", help="Optional SQLite WAL path.")
    p_rw.add_argument("--policy", help="Path to yarn_dye_policy.json.")
    p_rw.add_argument("--seed", help="Path to seed JSON.")

    p_prom = sub.add_parser("promote-gray", help="Promote staged gray edition to stable using CAS version.")
    p_prom.add_argument("--db", required=True, help="SQLite WAL database path.")
    p_prom.add_argument("--expected-cas", type=int, required=True, help="Expected CAS version integer.")
    p_prom.add_argument("--operator", default="release-cli", help="Operator identity.")
    p_prom.add_argument("--reason", default="CLI gray edition promotion", help="Audit reason.")
    p_prom.add_argument("--bypass-canary", action="store_true", help="Allow promotion even at 0% gray.")
    p_prom.add_argument("--policy", help="Path to yarn_dye_policy.json.")
    p_prom.add_argument("--seed", help="Optional seed JSON.")

    p_exp = sub.add_parser("export-report", help="Export persisted trace ledger to atomic JSON file.")
    p_exp.add_argument("--db", required=True, help="SQLite WAL database path.")
    p_exp.add_argument("--output", required=True, help="Destination JSON file path.")
    p_exp.add_argument("--limit", type=int, default=100)
    p_exp.add_argument("--edition-id", default=None)
    p_exp.add_argument("--policy", help="Path to yarn_dye_policy.json.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "demo":
        result = _run_demo(args)
    elif args.command == "degraded":
        result = _run_degraded(args)
    elif args.command == "rewrite":
        result = _run_rewrite(args)
    elif args.command == "promote-gray":
        result = _run_promote_gray(args)
    elif args.command == "export-report":
        result = _run_export_report(args)
    else:
        parser.error(f"Unknown command: {args.command}")
        return 2

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
