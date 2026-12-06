"""Public data contracts for M5 calibrated textile search intent scoring and abstention."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ScoreVerdict(str, Enum):
    """Decision outcome after temperature-scaled confidence and margin gating."""

    ACCEPT = "ACCEPT"
    REJECT_LOW_CONFIDENCE = "REJECT_LOW_CONFIDENCE"
    REJECT_AMBIGUOUS_TIE = "REJECT_AMBIGUOUS_TIE"
    REJECT_HIGH_ENTROPY = "REJECT_HIGH_ENTROPY"
    REJECT_OUT_OF_DOMAIN = "REJECT_OUT_OF_DOMAIN"
    REJECT_NON_FINITE = "REJECT_NON_FINITE"


@dataclass(frozen=True)
class IntentProbability:
    """Single intent candidate with raw logit, temperature-scaled logit, and calibrated probability."""

    intent: str
    raw_logit: float
    scaled_logit: float
    probability: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent": self.intent,
            "raw_logit": round(self.raw_logit, 6),
            "scaled_logit": round(self.scaled_logit, 6),
            "probability": round(self.probability, 6),
        }


@dataclass(frozen=True)
class IntentDecision:
    """Calibrated intent ranking and abstention decision for a textile query."""

    edition_id: str
    verdict: ScoreVerdict
    abstained: bool
    selected_intent: str | None
    top_intent: str
    confidence: float
    margin: float
    normalized_entropy: float
    temperature: float
    logsumexp_value: float
    distribution: tuple[IntentProbability, ...]
    reason: str
    feature_vector: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "verdict": self.verdict.value,
            "abstained": self.abstained,
            "selected_intent": self.selected_intent,
            "top_intent": self.top_intent,
            "confidence": round(self.confidence, 6),
            "margin": round(self.margin, 6),
            "normalized_entropy": round(self.normalized_entropy, 6),
            "temperature": round(self.temperature, 4),
            "logsumexp_value": round(self.logsumexp_value, 6),
            "distribution": [item.to_dict() for item in self.distribution],
            "reason": self.reason,
            "feature_vector": {k: round(v, 4) for k, v in self.feature_vector.items()},
        }


@dataclass(frozen=True)
class CalibrationBatchSummary:
    """Expected Calibration Error (ECE) and abstention metrics over a batch of scored examples."""

    sample_count: int
    accepted_count: int
    abstained_count: int
    accuracy_on_accepted: float
    expected_calibration_error: float
    temperature: float
    bin_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_count": self.sample_count,
            "accepted_count": self.accepted_count,
            "abstained_count": self.abstained_count,
            "accuracy_on_accepted": round(self.accuracy_on_accepted, 6),
            "expected_calibration_error": round(self.expected_calibration_error, 6),
            "temperature": round(self.temperature, 4),
            "bin_count": self.bin_count,
        }
