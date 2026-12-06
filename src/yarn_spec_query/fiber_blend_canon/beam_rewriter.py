"""Bounded beam-search fiber blend rewriter and ratio validator (TRAP-49)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from yarn_spec_query.count_parser.contracts import CountParseResult
from yarn_spec_query.dye_vocab_registry.contracts import EditionSnapshot, VocabEntry
from yarn_spec_query.fiber_blend_canon.contracts import (
    BlendComponent,
    BlendRewriteGraph,
    RewriteCandidate,
    RewriteEdge,
    RewriteNode,
)


_SHORTHAND_RATIO_RE = re.compile(
    r"(?P<tag>T/C|CVC|TR|NR)\s*(?P<r1>-?\d+(?:\.\d+)?)\s*/\s*(?P<r2>-?\d+(?:\.\d+)?)",
    re.I,
)
_PCT_AFTER_RE = re.compile(r"^\s*(?P<val>-?\d+(?:\.\d+)?)\s*%")
_PCT_BEFORE_RE = re.compile(r"(?P<val>-?\d+(?:\.\d+)?)\s*%\s*$")

_SHORTHAND_PAIRS: dict[str, tuple[tuple[str, str], tuple[str, str]]] = {
    "T/C": (("T", "聚酯纤维"), ("C", "棉")),
    "CVC": (("C", "棉"), ("T", "聚酯纤维")),
    "TR": (("T", "聚酯纤维"), ("V", "粘胶纤维")),
    "NR": (("N", "聚酰胺纤维"), ("V", "粘胶纤维")),
}


@dataclass(frozen=True)
class _DetectedSlot:
    slot_index: int
    alias: str
    start: int
    end: int
    explicit_ratio: float | None
    options: tuple[VocabEntry, ...]


def _match_shorthand_blends(
    text: str,
    vocab_by_alias: dict[str, list[VocabEntry]],
) -> tuple[list[_DetectedSlot], list[tuple[int, int]]]:
    slots: list[_DetectedSlot] = []
    occupied: list[tuple[int, int]] = []
    for match in _SHORTHAND_RATIO_RE.finditer(text):
        tag = match.group("tag").upper()
        if tag not in _SHORTHAND_PAIRS:
            continue
        r1 = float(match.group("r1"))
        r2 = float(match.group("r2"))
        (c1, n1), (c2, n2) = _SHORTHAND_PAIRS[tag]
        base_entries = vocab_by_alias.get(tag.lower()) or []
        base_cost = min((entry.edit_cost for entry in base_entries), default=0.12)
        occupied.append((match.start(), match.end()))
        slots.append(
            _DetectedSlot(
                slot_index=len(slots),
                alias=f"{tag}[1]",
                start=match.start(),
                end=match.end(),
                explicit_ratio=r1,
                options=(
                    VocabEntry(
                        term_id=f"sh-{tag}-1",
                        alias=tag,
                        canonical_code=c1,
                        canonical_name=n1,
                        edit_cost=base_cost,
                        default_ratio=None,
                        category="blend_shorthand",
                    ),
                ),
            )
        )
        slots.append(
            _DetectedSlot(
                slot_index=len(slots),
                alias=f"{tag}[2]",
                start=match.start(),
                end=match.end(),
                explicit_ratio=r2,
                options=(
                    VocabEntry(
                        term_id=f"sh-{tag}-2",
                        alias=tag,
                        canonical_code=c2,
                        canonical_name=n2,
                        edit_cost=base_cost,
                        default_ratio=None,
                        category="blend_shorthand",
                    ),
                ),
            )
        )
    return slots, occupied


def _detect_vocab_slots(
    normalized_text: str,
    snapshot: EditionSnapshot,
) -> tuple[list[_DetectedSlot], list[VocabEntry]]:
    """Locate fiber/blend slots and dye-process tags from active edition vocabulary."""
    vocab_by_alias: dict[str, list[VocabEntry]] = {}
    for entry in snapshot.vocab_terms:
        vocab_by_alias.setdefault(entry.alias.lower(), []).append(entry)

    slots, occupied = _match_shorthand_blends(normalized_text, vocab_by_alias)
    consumed_pct: list[tuple[int, int]] = []
    dye_tags: list[VocabEntry] = []
    lower_text = normalized_text.lower()

    # Longest aliases first to avoid partial substring shadowing.
    sorted_aliases = sorted(vocab_by_alias.keys(), key=lambda key: (-len(key), key))
    for alias_lower in sorted_aliases:
        entries = vocab_by_alias[alias_lower]
        if all(entry.category == "blend_shorthand" for entry in entries):
            continue
        search_from = 0
        while True:
            pos = lower_text.find(alias_lower, search_from)
            if pos < 0:
                break
            end = pos + len(alias_lower)
            search_from = end
            if any(not (end <= o_start or pos >= o_end) for o_start, o_end in occupied):
                continue
            # Require word boundaries for pure ASCII aliases like JC / OP.
            if alias_lower.isascii() and alias_lower.isalpha():
                left_ok = pos == 0 or not normalized_text[pos - 1].isalpha()
                right_ok = end == len(normalized_text) or not normalized_text[end].isalpha()
                if not (left_ok and right_ok):
                    continue
            occupied.append((pos, end))
            if all(entry.category == "dye_process" for entry in entries):
                dye_tags.append(entries[0])
                continue

            after_m = _PCT_AFTER_RE.match(normalized_text[end:])
            before_m = _PCT_BEFORE_RE.search(normalized_text[:pos]) if after_m is None else None
            explicit_ratio: float | None = None
            if after_m is not None:
                p_start = end + after_m.start()
                p_end = end + after_m.end()
                if not any(not (p_end <= cs or p_start >= ce) for cs, ce in consumed_pct):
                    explicit_ratio = float(after_m.group("val"))
                    consumed_pct.append((p_start, p_end))
            elif before_m is not None:
                p_start = before_m.start()
                p_end = before_m.end()
                if not any(not (p_end <= cs or p_start >= ce) for cs, ce in consumed_pct):
                    explicit_ratio = float(before_m.group("val"))
                    consumed_pct.append((p_start, p_end))

            sorted_opts = tuple(sorted(entries, key=lambda item: (item.edit_cost, item.canonical_code)))
            slots.append(
                _DetectedSlot(
                    slot_index=len(slots),
                    alias=normalized_text[pos:end],
                    start=pos,
                    end=end,
                    explicit_ratio=explicit_ratio,
                    options=sorted_opts,
                )
            )

    slots.sort(key=lambda item: (item.start, item.slot_index))
    return slots, dye_tags


def _normalize_component_ratios(
    raw_items: list[tuple[VocabEntry, float | None, str]],
    blend_cfg: dict[str, Any],
) -> tuple[tuple[BlendComponent, ...], bool, float, list[str]]:
    """Aggregate duplicate fiber codes and enforce 100% blend conservation constraints (TRAP-49)."""
    flags: list[str] = []
    if not raw_items:
        return (), False, 0.0, ["NO_FIBER_DETECTED"]

    merged: dict[str, dict[str, Any]] = {}
    has_negative = False
    for entry, explicit_ratio, surface_alias in raw_items:
        if explicit_ratio is not None and explicit_ratio < 0.0:
            has_negative = True
            flags.append(f"NEGATIVE_RATIO_REJECTED:{entry.canonical_code}={explicit_ratio:g}")
        bucket = merged.get(entry.canonical_code)
        if bucket is None:
            merged[entry.canonical_code] = {
                "code": entry.canonical_code,
                "name": entry.canonical_name,
                "ratios": [] if explicit_ratio is None else [explicit_ratio],
                "default_ratio": entry.default_ratio,
                "aliases": [surface_alias],
                "edit_cost": entry.edit_cost,
            }
        else:
            if explicit_ratio is not None:
                bucket["ratios"].append(explicit_ratio)
            if surface_alias not in bucket["aliases"]:
                bucket["aliases"].append(surface_alias)
            bucket["edit_cost"] = min(bucket["edit_cost"], entry.edit_cost)

    assigned: list[tuple[str, str, float, tuple[str, ...], float]] = []
    missing_indices: list[int] = []
    for bucket in merged.values():
        ratios = bucket["ratios"]
        if ratios:
            val = sum(ratios)
        elif len(merged) == 1 and bucket["default_ratio"] is not None:
            val = float(bucket["default_ratio"])
        elif len(merged) == 1:
            val = 100.0
        else:
            val = -1.0
            missing_indices.append(len(assigned))
        assigned.append(
            (
                str(bucket["code"]),
                str(bucket["name"]),
                val,
                tuple(bucket["aliases"]),
                float(bucket["edit_cost"]),
            )
        )

    if missing_indices:
        known_sum = sum(item[2] for idx, item in enumerate(assigned) if idx not in missing_indices)
        remaining = 100.0 - known_sum
        if len(missing_indices) == 1 and 0.0 < remaining <= 100.0 and not has_negative:
            idx = missing_indices[0]
            code, name, _val, aliases, cost = assigned[idx]
            assigned[idx] = (code, name, remaining, aliases, cost)
            flags.append(f"RATIO_INFERRED_COMPLEMENT:{code}={remaining:.1f}")
        else:
            flags.append("RATIO_MISSING_AMBIGUOUS")
            for idx in missing_indices:
                code, name, _val, aliases, cost = assigned[idx]
                assigned[idx] = (code, name, 0.0, aliases, cost)

    raw_sum = sum(item[2] for item in assigned)
    tol = float(blend_cfg.get("ratio_sum_tolerance", 1.5))
    strict_min = float(blend_cfg.get("strict_ratio_min_sum", 95.0))
    strict_max = float(blend_cfg.get("strict_ratio_max_sum", 105.0))

    ratio_valid = not has_negative and "RATIO_MISSING_AMBIGUOUS" not in flags
    normalized_components: list[BlendComponent] = []

    if ratio_valid and abs(raw_sum - 100.0) <= tol and raw_sum > 0.0:
        scale = 100.0 / raw_sum if abs(raw_sum - 100.0) > 1e-6 else 1.0
        if scale != 1.0:
            flags.append(f"RATIO_MINOR_RESCALED:{raw_sum:.2f}->100.0")
        for code, name, val, aliases, cost in assigned:
            normalized_components.append(
                BlendComponent(
                    canonical_code=code,
                    canonical_name=name,
                    ratio_pct=round(val * scale, 2),
                    source_aliases=aliases,
                    edit_cost=cost,
                )
            )
    else:
        if not has_negative and (raw_sum < strict_min or raw_sum > strict_max):
            ratio_valid = False
            flags.append(f"RATIO_SUM_OUT_OF_RANGE:{raw_sum:.2f}")
        elif not has_negative and abs(raw_sum - 100.0) > tol:
            ratio_valid = False
            flags.append(f"RATIO_SUM_DRIFT:{raw_sum:.2f}")
        for code, name, val, aliases, cost in assigned:
            normalized_components.append(
                BlendComponent(
                    canonical_code=code,
                    canonical_name=name,
                    ratio_pct=round(val, 2),
                    source_aliases=aliases,
                    edit_cost=cost,
                )
            )

    normalized_components.sort(key=lambda item: (-item.ratio_pct, item.canonical_code))
    return tuple(normalized_components), ratio_valid, round(raw_sum, 2), flags


def build_beam_rewrite_graph(
    count_result: CountParseResult,
    snapshot: EditionSnapshot,
    blend_cfg: dict[str, Any],
) -> BlendRewriteGraph:
    """Run bounded beam search with canonical state deduplication to construct rewrite DAG (TRAP-49)."""
    beam_width = max(1, int(blend_cfg.get("beam_width", 6)))
    max_edit_cost = float(blend_cfg.get("max_edit_cost", 2.4))
    slots, dye_tags = _detect_vocab_slots(count_result.normalized_text, snapshot)

    nodes: list[RewriteNode] = []
    edges: list[RewriteEdge] = []
    root_node = RewriteNode(
        node_id="n0_root",
        stage=0,
        canonical_signature="ROOT",
        cumulative_cost=0.0,
        score=0.0,
        components=(),
    )
    nodes.append(root_node)

    # Beam element: (node_id, cumulative_cost, chosen_items)
    frontier: list[tuple[str, float, list[tuple[VocabEntry, float | None, str]]]] = [("n0_root", 0.0, [])]
    states_expanded = 0
    states_pruned_budget = 0
    states_pruned_beam = 0
    states_deduplicated = 0
    node_seq = 1

    for stage_idx, slot in enumerate(slots, start=1):
        staged_by_sig: dict[
            str,
            tuple[str, float, list[tuple[VocabEntry, float | None, str]], RewriteNode, RewriteEdge],
        ] = {}
        for parent_id, parent_cost, chosen in frontier:
            for option in slot.options:
                states_expanded += 1
                new_cost = parent_cost + option.edit_cost
                if new_cost > max_edit_cost:
                    states_pruned_budget += 1
                    continue
                next_chosen = chosen + [(option, slot.explicit_ratio, slot.alias)]
                sig_parts = sorted(
                    f"{item[0].canonical_code}:{'' if item[1] is None else round(item[1], 1)}"
                    for item in next_chosen
                )
                signature = "|".join(sig_parts)

                existing = staged_by_sig.get(signature)
                if existing is not None:
                    states_deduplicated += 1
                    if new_cost >= existing[1]:
                        continue

                node_id = f"n{stage_idx}_{node_seq}"
                node_seq += 1
                node_obj = RewriteNode(
                    node_id=node_id,
                    stage=stage_idx,
                    canonical_signature=signature,
                    cumulative_cost=new_cost,
                    score=round(max(0.0, 2.0 - new_cost), 4),
                    components=(),
                )
                edge_obj = RewriteEdge(
                    from_node=parent_id,
                    to_node=node_id,
                    source_alias=slot.alias,
                    target_code=option.canonical_code,
                    target_name=option.canonical_name,
                    edit_cost=option.edit_cost,
                    category=option.category,
                )
                staged_by_sig[signature] = (node_id, new_cost, next_chosen, node_obj, edge_obj)

        ranked_stage = sorted(staged_by_sig.values(), key=lambda item: (item[1], item[3].canonical_signature))
        if len(ranked_stage) > beam_width:
            states_pruned_beam += len(ranked_stage) - beam_width
            ranked_stage = ranked_stage[:beam_width]

        if not ranked_stage:
            break
        frontier = []
        for node_id, cum_cost, chosen_items, node_obj, edge_obj in ranked_stage:
            nodes.append(node_obj)
            edges.append(edge_obj)
            frontier.append((node_id, cum_cost, chosen_items))

    count_labels = tuple(span.canonical_label for span in count_result.valid_spans)
    dye_tag_codes = tuple(sorted({tag.canonical_code for tag in dye_tags}))
    candidates: list[RewriteCandidate] = []
    all_flags: list[str] = []

    for idx, (_node_id, total_cost, chosen_items) in enumerate(frontier, start=1):
        components, ratio_valid, ratio_sum, ratio_flags = _normalize_component_ratios(chosen_items, blend_cfg)
        for flag in ratio_flags:
            if flag not in all_flags:
                all_flags.append(flag)
        blend_formula = "/".join(f"{comp.canonical_code}{comp.ratio_pct:g}" for comp in components) if components else "UNSPECIFIED"
        parts = list(count_labels)
        if blend_formula != "UNSPECIFIED":
            parts.append(blend_formula)
        parts.extend(dye_tag_codes)
        canonical_query = " ".join(parts) if parts else count_result.normalized_text.strip()

        raw_score = (
            (1.6 if count_labels else 0.0)
            + (1.8 if ratio_valid else -0.4)
            + 0.35 * len(components)
            - 0.75 * total_cost
        )
        candidates.append(
            RewriteCandidate(
                candidate_id=f"cand-{idx}",
                canonical_query=canonical_query,
                blend_formula=blend_formula,
                count_labels=count_labels,
                components=components,
                dye_tags=dye_tag_codes,
                total_edit_cost=total_cost,
                raw_score=raw_score,
                ratio_valid=ratio_valid,
                ratio_sum=ratio_sum,
            )
        )

    candidates.sort(key=lambda cand: (-cand.raw_score, cand.total_edit_cost, cand.blend_formula))
    best_cand = candidates[0] if candidates else None
    matched_aliases = tuple(slot.alias for slot in slots) + tuple(tag.alias for tag in dye_tags)

    return BlendRewriteGraph(
        edition_id=snapshot.edition_id,
        normalized_text=count_result.normalized_text,
        nodes=tuple(nodes),
        edges=tuple(edges),
        candidates=tuple(candidates),
        best_candidate=best_cand,
        matched_aliases=matched_aliases,
        degraded_flags=tuple(all_flags),
        beam_stats={
            "beam_width": beam_width,
            "slots_detected": len(slots),
            "states_expanded": states_expanded,
            "states_deduplicated": states_deduplicated,
            "states_pruned_budget": states_pruned_budget,
            "states_pruned_beam": states_pruned_beam,
        },
    )
