"""Character-aligned Unicode normalizer and mixed yarn count tokenizer (TRAP-45)."""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from yarn_spec_query.count_parser.contracts import (
    AlignedNormalization,
    CountSystem,
    YarnCountSpan,
)


_INVISIBLE_FORMAT_CATEGORIES = frozenset({"Cf"})
_SPACE_VARIANTS = frozenset({"\u00a0", "\u2000", "\u2001", "\u2002", "\u2003", "\u3000"})

# Patterns ordered from most specific (multi-part ply / filament) to simpler forms.
_COUNT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "nm_prefix_ply",
        re.compile(r"(?<![A-Za-z0-9.])(?P<ply>\d{1,2})\s*/\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>Nm)\b", re.I),
    ),
    (
        "denier_filament",
        re.compile(
            r"(?<![A-Za-z0-9.])(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>D)\s*/\s*(?P<fil>\d{1,4})\s*F\b",
            re.I,
        ),
    ),
    (
        "ne_or_s_with_ply",
        re.compile(
            r"(?<![0-9.])(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>Ne|S)(?:\s*/\s*(?P<ply>\d{1,2}))?(?![A-Za-z0-9])",
            re.I,
        ),
    ),
    (
        "nm_suffix_ply",
        re.compile(
            r"(?<![0-9.])(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>Nm)(?:\s*/\s*(?P<ply>\d{1,2}))?(?![A-Za-z0-9])",
            re.I,
        ),
    ),
    (
        "denier_simple",
        re.compile(
            r"(?<![0-9.])(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>D)(?:\s*/\s*(?P<ply>\d{1,2}))?(?![A-Za-z0-9])",
            re.I,
        ),
    ),
    (
        "tex_simple",
        re.compile(
            r"(?<![0-9.])(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>Tex)(?:\s*/\s*(?P<ply>\d{1,2}))?(?![A-Za-z0-9])",
            re.I,
        ),
    ),
)


def align_normalize_query(raw_query: str) -> AlignedNormalization:
    """Normalize fullwidth/NFKC characters while tracking exact raw [start, end) offsets (TRAP-45)."""
    norm_chars: list[str] = []
    norm_to_raw: list[tuple[int, int]] = []
    removed_zw: list[int] = []
    expanded_pos: list[int] = []

    for raw_idx, ch in enumerate(raw_query):
        if unicodedata.category(ch) in _INVISIBLE_FORMAT_CATEGORIES:
            removed_zw.append(raw_idx)
            continue
        if ch in _SPACE_VARIANTS:
            norm_chars.append(" ")
            norm_to_raw.append((raw_idx, raw_idx + 1))
            continue

        decomposed = unicodedata.normalize("NFKC", ch)
        if len(decomposed) != 1:
            expanded_pos.append(raw_idx)
        for out_ch in decomposed:
            norm_chars.append(out_ch)
            norm_to_raw.append((raw_idx, raw_idx + 1))

    return AlignedNormalization(
        raw_query=raw_query,
        normalized_text="".join(norm_chars),
        norm_to_raw=tuple(norm_to_raw),
        removed_zero_width_positions=tuple(removed_zw),
        nfkc_expanded_positions=tuple(expanded_pos),
    )


def convert_to_tex(
    system: CountSystem,
    nominal_value: float,
    ply: int,
    conversion_cfg: dict[str, Any],
) -> tuple[float, float, str | None]:
    """Convert Ne/Nm/D/Tex yarn count to single-strand and resultant Tex with physical bounds."""
    if nominal_value <= 0.0 or ply <= 0:
        return 0.0, 0.0, "ZERO_OR_NEGATIVE_COUNT"

    ne_factor = float(conversion_cfg.get("ne_to_tex_factor", 590.5))
    nm_factor = float(conversion_cfg.get("nm_to_tex_factor", 1000.0))
    denier_div = float(conversion_cfg.get("denier_to_tex_divisor", 9.0))
    min_tex = float(conversion_cfg.get("min_reasonable_tex", 1.0))
    max_tex = float(conversion_cfg.get("max_reasonable_tex", 2500.0))

    if system is CountSystem.NE:
        single_tex = ne_factor / nominal_value
    elif system is CountSystem.NM:
        single_tex = nm_factor / nominal_value
    elif system is CountSystem.DENIER:
        single_tex = nominal_value / denier_div
    else:
        single_tex = nominal_value

    resultant_tex = single_tex * float(ply)
    if resultant_tex < min_tex or resultant_tex > max_tex:
        return single_tex, resultant_tex, "TEX_OUT_OF_RANGE"
    return single_tex, resultant_tex, None


def _resolve_system(unit_text: str) -> CountSystem:
    lowered = unit_text.lower()
    if lowered in {"ne", "s"}:
        return CountSystem.NE
    if lowered == "nm":
        return CountSystem.NM
    if lowered == "d":
        return CountSystem.DENIER
    return CountSystem.TEX


def _format_canonical_label(
    system: CountSystem,
    nominal_value: float,
    ply: int,
    filament_count: int | None,
) -> str:
    val_str = f"{nominal_value:g}"
    if system is CountSystem.DENIER and filament_count is not None:
        return f"{val_str}D/{filament_count}F"
    if system is CountSystem.NM and ply > 1:
        return f"{ply}/{val_str}Nm"
    if ply > 1:
        return f"{val_str}{system.value}/{ply}"
    return f"{val_str}{system.value}"


def extract_count_spans(
    aligned: AlignedNormalization,
    conversion_cfg: dict[str, Any],
) -> tuple[list[YarnCountSpan], list[str], bool]:
    """Scan normalized text for yarn counts and project every span onto exact raw query offsets."""
    text = aligned.normalized_text
    occupied: list[tuple[int, int]] = []
    raw_matches: list[tuple[int, int, re.Match[str], str]] = []

    for rule_name, pattern in _COUNT_PATTERNS:
        for match in pattern.finditer(text):
            m_start, m_end = match.start(), match.end()
            if any(not (m_end <= o_start or m_start >= o_end) for o_start, o_end in occupied):
                continue
            occupied.append((m_start, m_end))
            raw_matches.append((m_start, m_end, match, rule_name))

    raw_matches.sort(key=lambda item: item[0])
    spans: list[YarnCountSpan] = []
    anomalies: list[str] = []
    drift_detected = False

    if aligned.removed_zero_width_positions:
        anomalies.append(f"ZERO_WIDTH_CHARS:{len(aligned.removed_zero_width_positions)}")
    if aligned.nfkc_expanded_positions:
        anomalies.append(f"NFKC_EXPANSION:{len(aligned.nfkc_expanded_positions)}")

    for m_start, m_end, match, _rule_name in raw_matches:
        raw_start, raw_end = aligned.project_span(m_start, m_end)
        if (
            raw_start != m_start
            or raw_end != m_end
            or any(pos < raw_end for pos in aligned.removed_zero_width_positions)
            or any(pos < raw_end for pos in aligned.nfkc_expanded_positions)
        ):
            drift_detected = True

        groups = match.groupdict()
        nominal_val = float(groups["val"])
        ply = int(groups["ply"]) if groups.get("ply") else 1
        fil_count = int(groups["fil"]) if groups.get("fil") else None
        system = _resolve_system(groups["unit"])

        single_tex, resultant_tex, anomaly = convert_to_tex(system, nominal_val, ply, conversion_cfg)
        is_valid = anomaly is None
        if anomaly is not None:
            anomalies.append(f"{anomaly}:{match.group(0)}")

        raw_surface = aligned.raw_query[raw_start:raw_end]
        canonical_label = _format_canonical_label(system, nominal_val, ply, fil_count)
        spans.append(
            YarnCountSpan(
                system=system,
                nominal_value=nominal_val,
                ply=ply,
                filament_count=fil_count,
                single_tex=single_tex,
                resultant_tex=resultant_tex,
                raw_start=raw_start,
                raw_end=raw_end,
                raw_surface=raw_surface,
                normalized_surface=match.group(0),
                canonical_label=canonical_label,
                is_valid=is_valid,
                anomaly_code=anomaly,
            )
        )

    return spans, anomalies, drift_detected
