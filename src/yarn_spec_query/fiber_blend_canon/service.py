"""Service facade for M2 fiber blend ratio normalization and beam rewrite generation."""

from __future__ import annotations

from typing import Any

from yarn_spec_query.count_parser.contracts import CountParseResult
from yarn_spec_query.dye_vocab_registry.contracts import EditionSnapshot
from yarn_spec_query.fiber_blend_canon.beam_rewriter import build_beam_rewrite_graph
from yarn_spec_query.fiber_blend_canon.contracts import BlendRewriteGraph


class FiberBlendCanonService:
    """Normalizes colloquial fiber aliases and blend ratios into bounded rewrite DAGs."""

    def __init__(self, policy_cfg: dict[str, Any] | None = None) -> None:
        cfg = policy_cfg or {}
        self._blend_cfg = dict(cfg.get("blend_rewrite") or {})
        self._rewrites_total = 0
        self._invalid_ratio_total = 0

    def update_policy(self, policy_cfg: dict[str, Any]) -> None:
        """Refresh beam width, edit budget, and ratio conservation parameters."""
        self._blend_cfg = dict(policy_cfg.get("blend_rewrite") or {})

    def canonicalize(
        self,
        count_result: CountParseResult,
        snapshot: EditionSnapshot,
    ) -> BlendRewriteGraph:
        """Generate a deduplicated beam-search rewrite graph under the active dictionary snapshot."""
        graph = build_beam_rewrite_graph(count_result, snapshot, self._blend_cfg)
        self._rewrites_total += 1
        if graph.best_candidate is None or not graph.best_candidate.ratio_valid:
            self._invalid_ratio_total += 1
        return graph

    def derive_fiber_weights(
        self,
        graph: BlendRewriteGraph,
    ) -> tuple[dict[str, float], str]:
        """Derive normalized fiber weights from the best merged composition for count re-basing.

        Ratio-valid blends contribute their conserved proportions (mode ``"ratio"``); blends with
        missing/invalid proportions (e.g. three-component blends lacking percentages) degrade to
        an equal-weight split across the merged fiber codes (mode ``"equal_fallback"``) so the
        conversion basis still follows the recalled fiber set instead of silently assuming cotton.
        """
        best = graph.best_candidate
        if best is None or not best.components:
            return {}, "default"
        if best.ratio_valid:
            total = sum(component.ratio_pct for component in best.components)
            if total > 0.0:
                return (
                    {
                        component.canonical_code: component.ratio_pct / total
                        for component in best.components
                        if component.ratio_pct > 0.0
                    },
                    "ratio",
                )
        codes: list[str] = []
        for component in best.components:
            if component.canonical_code not in codes:
                codes.append(component.canonical_code)
        share = 1.0 / len(codes)
        return {code: share for code in codes}, "equal_fallback"

    def explain_best_formula(self, graph: BlendRewriteGraph) -> dict[str, Any]:
        """Return a structured summary of the top canonical blend hypothesis."""
        best = graph.best_candidate
        if best is None:
            return {
                "edition_id": graph.edition_id,
                "canonical_query": graph.normalized_text,
                "blend_formula": "UNSPECIFIED",
                "ratio_valid": False,
                "degraded_flags": list(graph.degraded_flags),
            }
        return {
            "edition_id": graph.edition_id,
            "canonical_query": best.canonical_query,
            "blend_formula": best.blend_formula,
            "ratio_valid": best.ratio_valid,
            "ratio_sum": best.ratio_sum,
            "total_edit_cost": round(best.total_edit_cost, 4),
            "degraded_flags": list(graph.degraded_flags),
        }

    def stats(self) -> dict[str, int]:
        return {
            "rewrites_total": self._rewrites_total,
            "invalid_ratio_total": self._invalid_ratio_total,
        }
