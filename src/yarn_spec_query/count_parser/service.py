"""Service facade for M1 yarn count parsing and offset-preserving extraction."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from typing import Any

from yarn_spec_query.count_parser.contracts import (
    CompositeCountGroup,
    CountParseResult,
    CountSystem,
    YarnCountSpan,
)
from yarn_spec_query.count_parser.span_tokenizer import (
    align_normalize_query,
    extract_count_spans,
)


class CountParserService:
    """Parses mixed Ne/Nm/D/Tex yarn count specifications with verbatim raw offset alignment."""

    def __init__(self, policy_cfg: dict[str, Any] | None = None) -> None:
        cfg = policy_cfg or {}
        self._conversion_cfg = dict(cfg.get("count_conversion") or {})
        self._parsed_total = 0
        self._drift_repaired_total = 0
        self._recounted_total = 0
        self._basis_switched_total = 0

    def update_policy(self, policy_cfg: dict[str, Any]) -> None:
        """Refresh count conversion factors and the per-fiber Ne conversion basis."""
        self._conversion_cfg = dict(policy_cfg.get("count_conversion") or {})

    def parse(self, raw_query: str) -> CountParseResult:
        """Parse a single raw textile procurement query into aligned yarn count spans."""
        if not isinstance(raw_query, str):
            raise TypeError("raw_query must be a string")

        aligned = align_normalize_query(raw_query)
        spans, anomalies, drift_detected, groups = extract_count_spans(aligned, self._conversion_cfg)
        self._parsed_total += 1
        if drift_detected:
            self._drift_repaired_total += 1

        result = CountParseResult(
            raw_query=raw_query,
            normalized_text=aligned.normalized_text,
            spans=tuple(spans),
            anomalies=tuple(anomalies),
            offset_drift_detected=drift_detected,
            composite_groups=tuple(groups),
        )
        meta = {
            "raw_length": len(raw_query),
            "normalized_length": len(aligned.normalized_text),
            "removed_zero_width_count": len(aligned.removed_zero_width_positions),
            "nfkc_expanded_count": len(aligned.nfkc_expanded_positions),
            "tex_summary": [round(figure, 3) for figure in result.tex_summary()],
            "composite_group_count": len(result.valid_composite_groups),
        }
        return replace(result, meta=meta)

    def parse_batch(self, queries: list[str]) -> list[CountParseResult]:
        """Parse a sequence of queries deterministically."""
        return [self.parse(query) for query in queries]

    def recount_with_fiber_basis(
        self,
        count_result: CountParseResult,
        fiber_weights: dict[str, float],
        weight_mode: str = "ratio",
    ) -> CountParseResult:
        """Re-base Ne conversions on the merged fiber composition without touching raw offsets.

        The effective Ne->Tex factor is the composition-weighted per-fiber basis
        (``count_conversion.fiber_ne_basis``; unknown fibers fall back to the default cotton
        factor). Only numeric fields are recomputed on the existing spans — the query is never
        re-tokenized — so every recounted span and composite group still slices back to its exact
        raw ``[raw_start, raw_end)`` surface. Spans already flagged anomalous are passed through
        untouched (recount never resurrects invalid counts). Composite group totals are rebuilt
        from the recounted members so downstream ranking keeps scoring by the group total tex.
        """
        default_factor = float(self._conversion_cfg.get("ne_to_tex_factor", 590.5))
        basis_map = self._conversion_cfg.get("fiber_ne_basis") or {}
        min_tex = float(self._conversion_cfg.get("min_reasonable_tex", 1.0))
        max_tex = float(self._conversion_cfg.get("max_reasonable_tex", 2500.0))

        clean_weights = {
            str(code): float(weight)
            for code, weight in (fiber_weights or {}).items()
            if float(weight) > 0.0
        }
        if clean_weights:
            total_weight = sum(clean_weights.values())
            effective_factor = (
                sum(weight * float(basis_map.get(code, default_factor)) for code, weight in clean_weights.items())
                / total_weight
            )
        else:
            weight_mode = "default"
            effective_factor = default_factor

        basis_switched = abs(effective_factor - default_factor) > 1e-12
        new_spans: list[YarnCountSpan] = []
        adjustments: list[dict[str, Any]] = []
        for idx, span in enumerate(count_result.spans):
            if span.system is CountSystem.NE and span.is_valid and basis_switched:
                single_tex = effective_factor / span.nominal_value
                resultant_tex = single_tex * float(span.ply)
                anomaly = span.anomaly_code
                is_valid = span.is_valid
                if resultant_tex < min_tex or resultant_tex > max_tex:
                    anomaly = "TEX_OUT_OF_RANGE"
                    is_valid = False
                new_span = replace(
                    span,
                    single_tex=single_tex,
                    resultant_tex=resultant_tex,
                    is_valid=is_valid,
                    anomaly_code=anomaly,
                )
                adjustments.append(
                    {
                        "span_index": idx,
                        "system": span.system.value,
                        "raw_start": span.raw_start,
                        "raw_end": span.raw_end,
                        "raw_surface": span.raw_surface,
                        "original_resultant_tex": round(span.resultant_tex, 4),
                        "recounted_resultant_tex": round(resultant_tex, 4),
                    }
                )
                new_spans.append(new_span)
            else:
                new_spans.append(span)

        new_groups: list[CompositeCountGroup] = []
        for group in count_result.composite_groups:
            members = [new_spans[idx] for idx in group.member_indices]
            new_groups.append(
                replace(
                    group,
                    total_tex=sum(member.resultant_tex for member in members if member.is_valid),
                    is_valid=all(member.is_valid for member in members),
                )
            )

        anomalies = list(count_result.anomalies)
        if weight_mode == "equal_fallback" and clean_weights:
            anomalies.append("RECOUNT_EQUAL_WEIGHT_FALLBACK")

        basis_digest = hashlib.sha256(
            json.dumps(
                {
                    "weights": {code: round(weight, 8) for code, weight in sorted(clean_weights.items())},
                    "basis": {str(k): float(v) for k, v in sorted(basis_map.items())},
                    "default_factor": default_factor,
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()

        recounted = replace(
            count_result,
            spans=tuple(new_spans),
            anomalies=tuple(anomalies),
            composite_groups=tuple(new_groups),
        )
        meta = dict(count_result.meta)
        meta["tex_summary"] = [round(figure, 3) for figure in recounted.tex_summary()]
        meta["composite_group_count"] = len(recounted.valid_composite_groups)
        meta["fiber_recount"] = {
            "weight_mode": weight_mode,
            "fiber_weights": {code: round(weight, 6) for code, weight in sorted(clean_weights.items())},
            "default_ne_factor": default_factor,
            "effective_ne_factor": round(effective_factor, 6),
            "basis_switched": basis_switched,
            "basis_digest": basis_digest,
            "span_adjustments": adjustments,
            "composite_total_tex": [
                round(group.total_tex, 4) for group in recounted.valid_composite_groups
            ],
        }
        self._recounted_total += 1
        if basis_switched:
            self._basis_switched_total += 1
        return replace(recounted, meta=meta)

    def verify_span_slices(self, result: CountParseResult) -> bool:
        """Verify that every extracted span slices back to its exact raw surface string."""
        for span in result.spans:
            if span.raw_start < 0 or span.raw_end > len(result.raw_query):
                return False
            if result.raw_query[span.raw_start : span.raw_end] != span.raw_surface:
                return False
        return True

    def verify_group_slices(self, result: CountParseResult) -> bool:
        """Verify every composite group surface slices back to the exact raw query substring."""
        for group in result.composite_groups:
            if group.raw_start < 0 or group.raw_end > len(result.raw_query):
                return False
            if result.raw_query[group.raw_start : group.raw_end] != group.raw_surface:
                return False
        return True

    def summarize_spans(self, spans: tuple[YarnCountSpan, ...]) -> dict[str, Any]:
        """Compute aggregate linear-density summary for downstream scoring."""
        valid = [span for span in spans if span.is_valid]
        systems = sorted({span.system.value for span in valid})
        total_tex = sum(span.resultant_tex for span in valid)
        return {
            "valid_count": len(valid),
            "invalid_count": len(spans) - len(valid),
            "systems": systems,
            "combined_resultant_tex": round(total_tex, 4),
            "canonical_labels": [span.canonical_label for span in valid],
        }

    def summarize_result(self, result: CountParseResult) -> dict[str, Any]:
        """Group-aware aggregate: valid core-spun groups count once by their total tex."""
        summary = self.summarize_spans(result.spans)
        figures = result.tex_summary()
        summary["composite_group_count"] = len(result.valid_composite_groups)
        summary["composite_total_tex"] = round(
            sum(group.total_tex for group in result.valid_composite_groups), 4
        )
        summary["ranking_tex_summary"] = [round(figure, 4) for figure in figures]
        summary["ranking_combined_tex"] = round(sum(figures), 4)
        summary["canonical_labels"] = list(result.count_spec_labels())
        return summary

    def stats(self) -> dict[str, int]:
        return {
            "parsed_total": self._parsed_total,
            "drift_repaired_total": self._drift_repaired_total,
            "recounted_total": self._recounted_total,
            "basis_switched_total": self._basis_switched_total,
        }
