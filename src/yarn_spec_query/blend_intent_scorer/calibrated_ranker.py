"""Numerically stable LogSumExp/Softmax ranker with temperature calibration and abstention (TRAP-31, TRAP-44)."""

from __future__ import annotations

import math
from typing import Any, Sequence

from yarn_spec_query.blend_intent_scorer.contracts import (
    CalibrationBatchSummary,
    IntentDecision,
    IntentProbability,
    ScoreVerdict,
)
from yarn_spec_query.count_parser.contracts import CountParseResult, CountSystem
from yarn_spec_query.dye_vocab_registry.contracts import EditionSnapshot
from yarn_spec_query.fiber_blend_canon.contracts import BlendRewriteGraph


INTENT_CLASSES: tuple[str, ...] = (
    "COUNT_AND_BLEND_SPEC",
    "FILAMENT_DENIER_SPEC",
    "PURE_FIBER_STAPLE_SPEC",
    "DYE_PROCESS_COMPLIANCE_QUERY",
    "OUT_OF_DOMAIN_AMBIGUOUS",
)


def stable_logsumexp(values: Sequence[float]) -> float:
    """Compute log(sum(exp(x_i))) without overflow or underflow using max-shift stabilization (TRAP-31)."""
    if not values:
        raise ValueError("stable_logsumexp requires a non-empty sequence")
    for val in values:
        if not math.isfinite(val):
            raise ValueError(f"Non-finite logit encountered: {val}")
    max_val = max(values)
    shifted_sum = sum(math.exp(val - max_val) for val in values)
    return max_val + math.log(shifted_sum)


def stable_softmax_with_temperature(
    raw_logits: Sequence[float],
    temperature: float,
) -> tuple[list[float], list[float], float]:
    """Compute temperature-scaled probabilities in log-space to avoid exp overflow/underflow (TRAP-31, TRAP-44)."""
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise ValueError(f"Temperature must be finite and strictly positive, got {temperature}")
    if not raw_logits:
        raise ValueError("raw_logits must not be empty")
    scaled = [float(val) / float(temperature) for val in raw_logits]
    lse = stable_logsumexp(scaled)
    probs = [math.exp(val - lse) for val in scaled]
    total = sum(probs)
    if total <= 0.0 or not math.isfinite(total):
        raise ValueError("Softmax normalization produced invalid probability sum")
    probs = [p / total for p in probs]
    return probs, scaled, lse


def normalized_shannon_entropy(probs: Sequence[float]) -> float:
    """Compute Shannon entropy normalized to [0.0, 1.0] for K > 1 classes."""
    k = len(probs)
    if k <= 1:
        return 0.0
    raw_entropy = 0.0
    for p in probs:
        if p > 0.0:
            raw_entropy -= p * math.log(p)
    return max(0.0, min(1.0, raw_entropy / math.log(k)))


def extract_intent_logits(
    count_result: CountParseResult,
    rewrite_graph: BlendRewriteGraph,
    snapshot: EditionSnapshot,
    azo_blocked: bool,
    feature_weights: dict[str, Any],
) -> tuple[dict[str, float], dict[str, float]]:
    """Derive interpretable domain logits across the 5 textile procurement query intents."""
    valid_spans = count_result.valid_spans
    has_count = 1.0 if valid_spans else 0.0
    has_denier = 1.0 if any(span.system is CountSystem.DENIER for span in valid_spans) else 0.0
    has_staple = 1.0 if any(span.system in {CountSystem.NE, CountSystem.NM} for span in valid_spans) else 0.0
    valid_groups = count_result.valid_composite_groups
    has_composite = 1.0 if valid_groups else 0.0
    composite_total_tex = float(sum(group.total_tex for group in valid_groups))
    composite_member_indices = {idx for group in valid_groups for idx in group.member_indices}
    # Denier segments absorbed into a core-spun composite are the filament core of one composite
    # yarn, not a standalone filament spec; only denier spans outside valid groups count as
    # independent filament-denier evidence.
    has_standalone_denier = any(
        span.is_valid and span.system is CountSystem.DENIER and idx not in composite_member_indices
        for idx, span in enumerate(count_result.spans)
    )
    filament_spec_evidence = 1.0 if (has_standalone_denier or (has_denier > 0.0 and has_composite == 0.0)) else 0.0
    best = rewrite_graph.best_candidate
    comp_count = float(len(best.components)) if best is not None else 0.0
    ratio_valid = 1.0 if (best is not None and best.ratio_valid) else 0.0
    total_edit_cost = float(best.total_edit_cost) if best is not None else 0.0
    dye_tag_count = float(len(best.dye_tags)) if best is not None else 0.0
    vocab_hits = float(len(rewrite_graph.matched_aliases))

    w_count = float(feature_weights.get("count_match", 1.45))
    w_blend = float(feature_weights.get("blend_valid", 1.25))
    w_vocab = float(feature_weights.get("vocab_coverage", 1.15))
    w_edit = float(feature_weights.get("edit_penalty", -0.65))
    w_comp = float(feature_weights.get("compliance_penalty", -1.80))

    is_multi_blend = 1.0 if comp_count >= 2.0 else 0.0
    # A core-spun composite yarn is never a "pure staple" spec: its segments merge into one total tex.
    is_pure_fiber = 1.0 if (comp_count == 1.0 and has_composite == 0.0) else 0.0
    has_any_signal = 1.0 if (has_count > 0.0 or vocab_hits > 0.0) else 0.0

    features = {
        "has_count": has_count,
        "has_denier": has_denier,
        "has_staple": has_staple,
        "has_composite": has_composite,
        "composite_group_count": float(len(valid_groups)),
        "composite_total_tex": composite_total_tex,
        "filament_spec_evidence": filament_spec_evidence,
        "component_count": comp_count,
        "ratio_valid": ratio_valid,
        "total_edit_cost": total_edit_cost,
        "dye_tag_count": dye_tag_count,
        "vocab_hits": vocab_hits,
        "azo_blocked": 1.0 if azo_blocked else 0.0,
        "edition_vocab_size": float(len(snapshot.vocab_terms)),
    }

    logits: dict[str, float] = {
        "COUNT_AND_BLEND_SPEC": (
            w_count * has_count
            + w_blend * ratio_valid
            + 1.65 * is_multi_blend
            + 0.85 * has_composite
            + 0.35 * min(vocab_hits, 4.0)
            + w_edit * total_edit_cost
            + (0.5 * w_comp if azo_blocked else 0.0)
        ),
        "FILAMENT_DENIER_SPEC": (
            w_count * filament_spec_evidence * 1.45
            + 0.75 * has_count
            + 0.45 * ratio_valid
            - 0.60 * has_staple
            + w_edit * total_edit_cost
        ),
        "PURE_FIBER_STAPLE_SPEC": (
            w_count * has_staple * 1.15
            + 1.85 * is_pure_fiber
            + w_blend * ratio_valid
            - 0.90 * is_multi_blend
            + w_edit * total_edit_cost
        ),
        "DYE_PROCESS_COMPLIANCE_QUERY": (
            1.75 * min(dye_tag_count, 2.0)
            + (1.50 if azo_blocked else 0.0)
            + 0.40 * w_vocab * min(vocab_hits, 2.0)
            - 0.30 * has_count
        ),
        "OUT_OF_DOMAIN_AMBIGUOUS": (
            2.40 * (1.0 - has_any_signal)
            + 0.85 * (1.0 - ratio_valid) * (1.0 - has_count)
            - 1.10 * has_count
            - 0.90 * ratio_valid
        ),
    }
    return logits, features


def evaluate_calibrated_decision(
    edition_id: str,
    intent_logits: dict[str, float],
    temperature: float,
    cal_cfg: dict[str, Any],
    feature_vector: dict[str, float] | None = None,
) -> IntentDecision:
    """Apply temperature scaling, compute entropy/margin, and abstain on low-confidence or ties (TRAP-31, TRAP-44)."""
    ordered_intents = list(intent_logits.keys())
    raw_values = [float(intent_logits[name]) for name in ordered_intents]

    if not ordered_intents or any(not math.isfinite(val) for val in raw_values):
        return IntentDecision(
            edition_id=edition_id,
            verdict=ScoreVerdict.REJECT_NON_FINITE,
            abstained=True,
            selected_intent=None,
            top_intent="NONE",
            confidence=0.0,
            margin=0.0,
            normalized_entropy=1.0,
            temperature=temperature if math.isfinite(temperature) and temperature > 0 else 1.0,
            logsumexp_value=0.0,
            distribution=(),
            reason="Non-finite logit values detected; refusing unsafe classification",
            feature_vector=dict(feature_vector or {}),
        )

    probs, scaled, lse = stable_softmax_with_temperature(raw_values, temperature)
    items = [
        IntentProbability(
            intent=name,
            raw_logit=raw_val,
            scaled_logit=sc_val,
            probability=prob,
        )
        for name, raw_val, sc_val, prob in zip(ordered_intents, raw_values, scaled, probs)
    ]
    items.sort(key=lambda item: (-item.probability, item.intent))

    top1 = items[0]
    top2_prob = items[1].probability if len(items) >= 2 else 0.0
    margin = max(0.0, top1.probability - top2_prob)
    norm_entropy = normalized_shannon_entropy(probs)

    min_conf = float(cal_cfg.get("min_confidence", 0.56))
    min_margin = float(cal_cfg.get("min_margin", 0.12))
    max_entropy = float(cal_cfg.get("max_normalized_entropy", 0.82))

    if top1.intent == "OUT_OF_DOMAIN_AMBIGUOUS":
        verdict = ScoreVerdict.REJECT_OUT_OF_DOMAIN
        abstained = True
        selected = None
        reason = f"Query classified as out-of-domain/ambiguous (p={top1.probability:.3f})"
    elif margin < min_margin:
        verdict = ScoreVerdict.REJECT_AMBIGUOUS_TIE
        abstained = True
        selected = None
        reason = f"Top-2 margin {margin:.4f} below threshold {min_margin:.4f}"
    elif top1.probability < min_conf:
        verdict = ScoreVerdict.REJECT_LOW_CONFIDENCE
        abstained = True
        selected = None
        reason = f"Calibrated confidence {top1.probability:.4f} below threshold {min_conf:.4f}"
    elif norm_entropy > max_entropy:
        verdict = ScoreVerdict.REJECT_HIGH_ENTROPY
        abstained = True
        selected = None
        reason = f"Normalized entropy {norm_entropy:.4f} exceeds ceiling {max_entropy:.4f}"
    else:
        verdict = ScoreVerdict.ACCEPT
        abstained = False
        selected = top1.intent
        reason = f"Calibrated intent accepted with confidence {top1.probability:.4f} and margin {margin:.4f}"

    return IntentDecision(
        edition_id=edition_id,
        verdict=verdict,
        abstained=abstained,
        selected_intent=selected,
        top_intent=top1.intent,
        confidence=top1.probability,
        margin=margin,
        normalized_entropy=norm_entropy,
        temperature=temperature,
        logsumexp_value=lse,
        distribution=tuple(items),
        reason=reason,
        feature_vector=dict(feature_vector or {}),
    )


def compute_expected_calibration_error(
    predictions: Sequence[tuple[float, bool]],
    bin_count: int = 10,
    temperature: float = 1.0,
    accepted_count: int | None = None,
) -> CalibrationBatchSummary:
    """Compute binned Expected Calibration Error (ECE) over (confidence, is_correct) tuples (TRAP-44)."""
    total = len(predictions)
    bins = max(1, int(bin_count))
    if total == 0:
        return CalibrationBatchSummary(
            sample_count=0,
            accepted_count=0,
            abstained_count=0,
            accuracy_on_accepted=0.0,
            expected_calibration_error=0.0,
            temperature=temperature,
            bin_count=bins,
        )

    bucket_conf: list[list[float]] = [[] for _ in range(bins)]
    bucket_acc: list[list[float]] = [[] for _ in range(bins)]
    correct_total = 0
    for conf, is_correct in predictions:
        clamped = max(0.0, min(1.0, float(conf)))
        idx = min(bins - 1, int(clamped * bins))
        bucket_conf[idx].append(clamped)
        acc_val = 1.0 if is_correct else 0.0
        bucket_acc[idx].append(acc_val)
        correct_total += int(is_correct)

    ece = 0.0
    for confs, accs in zip(bucket_conf, bucket_acc):
        if not confs:
            continue
        avg_conf = sum(confs) / len(confs)
        avg_acc = sum(accs) / len(accs)
        ece += (len(confs) / total) * abs(avg_acc - avg_conf)

    acc_n = total if accepted_count is None else accepted_count
    abstained_n = max(0, total - acc_n)
    return CalibrationBatchSummary(
        sample_count=total,
        accepted_count=acc_n,
        abstained_count=abstained_n,
        accuracy_on_accepted=correct_total / total,
        expected_calibration_error=ece,
        temperature=temperature,
        bin_count=bins,
    )
