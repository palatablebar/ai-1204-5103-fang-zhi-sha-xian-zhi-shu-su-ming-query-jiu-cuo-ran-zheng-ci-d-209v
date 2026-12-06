"""Service facade for M1 yarn count parsing and offset-preserving extraction."""

from __future__ import annotations

from typing import Any

from yarn_spec_query.count_parser.contracts import CountParseResult, YarnCountSpan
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

    def parse(self, raw_query: str) -> CountParseResult:
        """Parse a single raw textile procurement query into aligned yarn count spans."""
        if not isinstance(raw_query, str):
            raise TypeError("raw_query must be a string")

        aligned = align_normalize_query(raw_query)
        spans, anomalies, drift_detected = extract_count_spans(aligned, self._conversion_cfg)
        self._parsed_total += 1
        if drift_detected:
            self._drift_repaired_total += 1

        meta = {
            "raw_length": len(raw_query),
            "normalized_length": len(aligned.normalized_text),
            "removed_zero_width_count": len(aligned.removed_zero_width_positions),
            "nfkc_expanded_count": len(aligned.nfkc_expanded_positions),
            "tex_summary": [round(span.resultant_tex, 3) for span in spans if span.is_valid],
        }
        return CountParseResult(
            raw_query=raw_query,
            normalized_text=aligned.normalized_text,
            spans=tuple(spans),
            anomalies=tuple(anomalies),
            offset_drift_detected=drift_detected,
            meta=meta,
        )

    def parse_batch(self, queries: list[str]) -> list[CountParseResult]:
        """Parse a sequence of queries deterministically."""
        return [self.parse(query) for query in queries]

    def verify_span_slices(self, result: CountParseResult) -> bool:
        """Verify that every extracted span slices back to its exact raw surface string."""
        for span in result.spans:
            if span.raw_start < 0 or span.raw_end > len(result.raw_query):
                return False
            if result.raw_query[span.raw_start : span.raw_end] != span.raw_surface:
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

    def stats(self) -> dict[str, int]:
        return {
            "parsed_total": self._parsed_total,
            "drift_repaired_total": self._drift_repaired_total,
        }
