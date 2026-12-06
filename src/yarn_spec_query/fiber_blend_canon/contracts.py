"""Public data contracts for M2 fiber blend canonicalization and beam rewrite graphs."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class BlendComponent:
    """Normalized fiber component in a textile blend specification."""

    canonical_code: str
    canonical_name: str
    ratio_pct: float
    source_aliases: tuple[str, ...]
    edit_cost: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "canonical_code": self.canonical_code,
            "canonical_name": self.canonical_name,
            "ratio_pct": round(self.ratio_pct, 2),
            "source_aliases": list(self.source_aliases),
            "edit_cost": round(self.edit_cost, 4),
        }


@dataclass(frozen=True)
class RewriteNode:
    """Vertex in the canonical query rewrite DAG."""

    node_id: str
    stage: int
    canonical_signature: str
    cumulative_cost: float
    score: float
    components: tuple[BlendComponent, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "stage": self.stage,
            "canonical_signature": self.canonical_signature,
            "cumulative_cost": round(self.cumulative_cost, 4),
            "score": round(self.score, 4),
            "components": [comp.to_dict() for comp in self.components],
        }


@dataclass(frozen=True)
class RewriteEdge:
    """Directed transition between rewrite states representing a vocabulary substitution."""

    from_node: str
    to_node: str
    source_alias: str
    target_code: str
    target_name: str
    edit_cost: float
    category: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "from_node": self.from_node,
            "to_node": self.to_node,
            "source_alias": self.source_alias,
            "target_code": self.target_code,
            "target_name": self.target_name,
            "edit_cost": round(self.edit_cost, 4),
            "category": self.category,
        }


@dataclass(frozen=True)
class RewriteCandidate:
    """Ranked end-to-end rewrite hypothesis combining yarn counts and fiber blend formula."""

    candidate_id: str
    canonical_query: str
    blend_formula: str
    count_labels: tuple[str, ...]
    components: tuple[BlendComponent, ...]
    dye_tags: tuple[str, ...]
    total_edit_cost: float
    raw_score: float
    ratio_valid: bool
    ratio_sum: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "canonical_query": self.canonical_query,
            "blend_formula": self.blend_formula,
            "count_labels": list(self.count_labels),
            "components": [comp.to_dict() for comp in self.components],
            "dye_tags": list(self.dye_tags),
            "total_edit_cost": round(self.total_edit_cost, 4),
            "raw_score": round(self.raw_score, 4),
            "ratio_valid": self.ratio_valid,
            "ratio_sum": round(self.ratio_sum, 2),
        }


@dataclass(frozen=True)
class BlendRewriteGraph:
    """Complete beam-search rewrite DAG and normalized blend candidates for one query."""

    edition_id: str
    normalized_text: str
    nodes: tuple[RewriteNode, ...]
    edges: tuple[RewriteEdge, ...]
    candidates: tuple[RewriteCandidate, ...]
    best_candidate: RewriteCandidate | None
    matched_aliases: tuple[str, ...]
    degraded_flags: tuple[str, ...] = ()
    beam_stats: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "normalized_text": self.normalized_text,
            "node_count": len(self.nodes),
            "edge_count": len(self.edges),
            "nodes": [node.to_dict() for node in self.nodes],
            "edges": [edge.to_dict() for edge in self.edges],
            "candidates": [cand.to_dict() for cand in self.candidates],
            "best_candidate": None if self.best_candidate is None else self.best_candidate.to_dict(),
            "matched_aliases": list(self.matched_aliases),
            "degraded_flags": list(self.degraded_flags),
            "beam_stats": dict(self.beam_stats),
        }
