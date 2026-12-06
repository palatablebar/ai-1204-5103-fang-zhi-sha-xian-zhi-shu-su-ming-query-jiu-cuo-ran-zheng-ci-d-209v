"""Public data contracts for M1 yarn count parsing and offset alignment."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class CountSystem(str, Enum):
    """Supported textile yarn linear density measurement systems."""

    NE = "Ne"
    NM = "Nm"
    DENIER = "D"
    TEX = "Tex"


@dataclass(frozen=True)
class AlignedNormalization:
    """Normalized text paired with a per-character map back to raw query offsets."""

    raw_query: str
    normalized_text: str
    norm_to_raw: tuple[tuple[int, int], ...]
    removed_zero_width_positions: tuple[int, ...] = ()
    nfkc_expanded_positions: tuple[int, ...] = ()

    def project_span(self, norm_start: int, norm_end: int) -> tuple[int, int]:
        """Project a half-open normalized span [norm_start, norm_end) onto raw offsets."""
        if norm_start < 0 or norm_end <= norm_start or norm_end > len(self.norm_to_raw):
            raise ValueError(
                f"Invalid normalized span [{norm_start}, {norm_end}) for length {len(self.norm_to_raw)}"
            )
        raw_start = self.norm_to_raw[norm_start][0]
        raw_end = self.norm_to_raw[norm_end - 1][1]
        return raw_start, raw_end

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_length": len(self.raw_query),
            "normalized_length": len(self.normalized_text),
            "normalized_text": self.normalized_text,
            "removed_zero_width_count": len(self.removed_zero_width_positions),
            "nfkc_expanded_count": len(self.nfkc_expanded_positions),
        }


@dataclass(frozen=True)
class YarnCountSpan:
    """Structured yarn specification token anchored to exact raw string offsets."""

    system: CountSystem
    nominal_value: float
    ply: int
    filament_count: int | None
    single_tex: float
    resultant_tex: float
    raw_start: int
    raw_end: int
    raw_surface: str
    normalized_surface: str
    canonical_label: str
    is_valid: bool = True
    anomaly_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "system": self.system.value,
            "nominal_value": round(self.nominal_value, 4),
            "ply": self.ply,
            "filament_count": self.filament_count,
            "single_tex": round(self.single_tex, 4),
            "resultant_tex": round(self.resultant_tex, 4),
            "raw_start": self.raw_start,
            "raw_end": self.raw_end,
            "raw_surface": self.raw_surface,
            "normalized_surface": self.normalized_surface,
            "canonical_label": self.canonical_label,
            "is_valid": self.is_valid,
            "anomaly_code": self.anomaly_code,
        }


@dataclass(frozen=True)
class CountParseResult:
    """Aggregated parsing result for a raw procurement search query."""

    raw_query: str
    normalized_text: str
    spans: tuple[YarnCountSpan, ...] = ()
    anomalies: tuple[str, ...] = ()
    offset_drift_detected: bool = False
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def valid_spans(self) -> tuple[YarnCountSpan, ...]:
        return tuple(span for span in self.spans if span.is_valid)

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_query": self.raw_query,
            "normalized_text": self.normalized_text,
            "span_count": len(self.spans),
            "valid_span_count": len(self.valid_spans),
            "spans": [span.to_dict() for span in self.spans],
            "anomalies": list(self.anomalies),
            "offset_drift_detected": self.offset_drift_detected,
            "meta": dict(self.meta),
        }
