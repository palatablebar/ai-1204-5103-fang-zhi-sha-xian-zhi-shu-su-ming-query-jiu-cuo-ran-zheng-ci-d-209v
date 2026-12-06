"""Service facade for M5 temperature-calibrated textile intent scoring and abstention."""

from __future__ import annotations

from typing import Any, Sequence

from yarn_spec_query.blend_intent_scorer.calibrated_ranker import (
    compute_expected_calibration_error,
    evaluate_calibrated_decision,
    extract_intent_logits,
    stable_logsumexp,
    stable_softmax_with_temperature,
)
from yarn_spec_query.blend_intent_scorer.contracts import (
    CalibrationBatchSummary,
    IntentDecision,
)
from yarn_spec_query.count_parser.contracts import CountParseResult
from yarn_spec_query.dye_vocab_registry.contracts import EditionSnapshot
from yarn_spec_query.fiber_blend_canon.contracts import BlendRewriteGraph


class BlendIntentScorerService:
    """Scores parsed and canonicalized yarn queries with temperature scaling and abstention."""

    def __init__(self, policy_cfg: dict[str, Any] | None = None) -> None:
        cfg = policy_cfg or {}
        self._cal_cfg = dict(cfg.get("intent_calibration") or {})
        self._scored_total = 0
        self._abstained_total = 0

    def update_policy(self, policy_cfg: dict[str, Any]) -> None:
        """Refresh calibration temperature, confidence, margin, and entropy thresholds."""
        self._cal_cfg = dict(policy_cfg.get("intent_calibration") or {})

    def score_query(
        self,
        count_result: CountParseResult,
        rewrite_graph: BlendRewriteGraph,
        snapshot: EditionSnapshot,
        azo_blocked: bool = False,
        temperature_override: float | None = None,
    ) -> IntentDecision:
        """Score a textile query under the active edition temperature and abstention thresholds."""
        feature_weights = dict(self._cal_cfg.get("feature_weights") or {})
        logits, features = extract_intent_logits(
            count_result=count_result,
            rewrite_graph=rewrite_graph,
            snapshot=snapshot,
            azo_blocked=azo_blocked,
            feature_weights=feature_weights,
        )
        temperature = (
            float(temperature_override)
            if temperature_override is not None
            else float(snapshot.temperature or self._cal_cfg.get("temperature", 1.35))
        )
        decision = evaluate_calibrated_decision(
            edition_id=snapshot.edition_id,
            intent_logits=logits,
            temperature=temperature,
            cal_cfg=self._cal_cfg,
            feature_vector=features,
        )
        self._scored_total += 1
        if decision.abstained:
            self._abstained_total += 1
        return decision

    def score_raw_logits(
        self,
        intent_logits: dict[str, float],
        temperature: float | None = None,
        edition_id: str = "direct-logits",
    ) -> IntentDecision:
        """Score externally supplied logits directly for calibration verification or API diagnostics."""
        temp = float(
            temperature if temperature is not None else self._cal_cfg.get("temperature", 1.35)
        )
        decision = evaluate_calibrated_decision(
            edition_id=edition_id,
            intent_logits=intent_logits,
            temperature=temp,
            cal_cfg=self._cal_cfg,
        )
        self._scored_total += 1
        if decision.abstained:
            self._abstained_total += 1
        return decision

    def compute_batch_calibration(
        self,
        scored_pairs: Sequence[tuple[float, bool]],
        temperature: float | None = None,
    ) -> CalibrationBatchSummary:
        """Compute ECE over a labeled validation batch."""
        temp = float(
            temperature if temperature is not None else self._cal_cfg.get("temperature", 1.35)
        )
        bins = int(self._cal_cfg.get("ece_bins", 10))
        return compute_expected_calibration_error(
            predictions=scored_pairs,
            bin_count=bins,
            temperature=temp,
        )

    def stable_probabilities(self, logits: Sequence[float], temperature: float = 1.0) -> tuple[list[float], float]:
        """Expose max-shifted softmax and logsumexp for numeric invariance checks."""
        probs, _scaled, lse = stable_softmax_with_temperature(logits, temperature)
        return probs, lse

    def logsumexp(self, logits: Sequence[float]) -> float:
        return stable_logsumexp(logits)

    def stats(self) -> dict[str, int]:
        return {
            "scored_total": self._scored_total,
            "abstained_total": self._abstained_total,
        }
