"""Deterministic multi-rule precedence resolver and UTC half-open window gate (TRAP-19, TRAP-25)."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any

from yarn_spec_query.azo_ban_filter.contracts import (
    AzoBlockTicket,
    ComplianceVerdict,
    RuleEvaluationHit,
    WindowStatus,
)
from yarn_spec_query.dye_vocab_registry.contracts import DyeComplianceRule, EditionSnapshot


DEFAULT_SEVERITY_RANK: dict[str, int] = {
    "HARD_BLOCK": 100,
    "QUARANTINE": 70,
    "ALLOW_OVERRIDE": 60,
    "WARN": 30,
}


def parse_utc_timestamp(ts_text: str) -> datetime:
    """Parse ISO-8601 timestamp into timezone-aware UTC datetime, rejecting naive strings (TRAP-25)."""
    cleaned = ts_text.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    parsed = datetime.fromisoformat(cleaned)
    if parsed.tzinfo is None:
        raise ValueError(f"Naive timestamp without timezone offset is forbidden: {ts_text}")
    return parsed.astimezone(timezone.utc)


def check_effective_window(
    reference_utc: datetime,
    effective_from: str,
    effective_to: str | None,
) -> tuple[WindowStatus, str, str | None]:
    """Evaluate strict half-open interval [effective_from_utc, effective_to_utc) in UTC (TRAP-25)."""
    start_dt = parse_utc_timestamp(effective_from)
    end_dt = None if effective_to is None else parse_utc_timestamp(effective_to)
    if end_dt is not None and end_dt <= start_dt:
        return WindowStatus.INVALID_WINDOW, start_dt.isoformat(), end_dt.isoformat()
    if reference_utc < start_dt:
        return (
            WindowStatus.NOT_YET_EFFECTIVE,
            start_dt.isoformat(),
            None if end_dt is None else end_dt.isoformat(),
        )
    if end_dt is not None and reference_utc >= end_dt:
        return WindowStatus.EXPIRED, start_dt.isoformat(), end_dt.isoformat()
    return WindowStatus.ACTIVE, start_dt.isoformat(), None if end_dt is None else end_dt.isoformat()


def _sort_hits_deterministic(hits: list[RuleEvaluationHit]) -> list[RuleEvaluationHit]:
    """Order matched rules deterministically by non-overridable flag, priority, severity, rule_id (TRAP-19)."""
    return sorted(
        hits,
        key=lambda hit: (
            1 if hit.non_overridable and hit.action == "HARD_BLOCK" else 0,
            hit.priority,
            hit.severity_rank,
            hit.rule_id,
        ),
        reverse=True,
    )


def evaluate_azo_compliance(
    normalized_query: str,
    snapshot: EditionSnapshot,
    azo_cfg: dict[str, Any],
    reference_utc_iso: str | None = None,
    reported_fastness: float | None = None,
) -> AzoBlockTicket:
    """Evaluate all dye ban rules with deterministic precedence and UTC half-open windowing."""
    ref_text = reference_utc_iso or str(
        azo_cfg.get("default_reference_utc", "2026-06-15T08:00:00+00:00")
    )
    ref_dt = parse_utc_timestamp(ref_text)
    severity_map = dict(DEFAULT_SEVERITY_RANK)
    severity_map.update({k: int(v) for k, v in (azo_cfg.get("severity_rank") or {}).items()})
    hard_block_locked = bool(azo_cfg.get("hard_block_non_overridable", True))
    min_global_fastness = float(azo_cfg.get("min_colorfastness_grade", 3.5))

    query_lower = normalized_query.lower()
    active_hits: list[RuleEvaluationHit] = []
    window_skipped: list[RuleEvaluationHit] = []
    audit_notes: list[str] = []
    fastness_violation = False

    for rule in snapshot.compliance_rules:
        if rule.dye_keyword.lower() not in query_lower:
            continue
        win_status, start_iso, end_iso = check_effective_window(
            ref_dt, rule.effective_from, rule.effective_to
        )
        sev_rank = severity_map.get(rule.action, 20)
        fastness_breached = (
            rule.min_fastness is not None
            and reported_fastness is not None
            and reported_fastness < rule.min_fastness
        )
        reason_text = f"matched keyword '{rule.dye_keyword}' under {rule.regulation_ref}"
        if fastness_breached:
            reason_text += f" (fastness {reported_fastness:.1f} < {rule.min_fastness:.1f})"

        hit = RuleEvaluationHit(
            rule_id=rule.rule_id,
            dye_keyword=rule.dye_keyword,
            chemical_family=rule.chemical_family,
            action=rule.action,
            priority=rule.priority,
            severity_rank=sev_rank,
            non_overridable=rule.non_overridable,
            window_status=win_status,
            effective_from_utc=start_iso,
            effective_to_utc=end_iso,
            regulation_ref=rule.regulation_ref,
            fastness_breached=fastness_breached,
            reason=reason_text,
        )
        if win_status is WindowStatus.ACTIVE:
            active_hits.append(hit)
            if fastness_breached:
                fastness_violation = True
        else:
            window_skipped.append(hit)
            audit_notes.append(f"WINDOW_SKIPPED:{rule.rule_id}:{win_status.value}")

    if reported_fastness is not None and reported_fastness < min_global_fastness:
        fastness_violation = True
        synthetic_action = "QUARANTINE" if reported_fastness < 2.5 else "WARN"
        active_hits.append(
            RuleEvaluationHit(
                rule_id="FASTNESS-POLICY-FLOOR",
                dye_keyword=f"fastness:{reported_fastness:.1f}",
                chemical_family="colorfastness_substandard",
                action=synthetic_action,
                priority=65 if synthetic_action == "QUARANTINE" else 45,
                severity_rank=severity_map.get(synthetic_action, 30),
                non_overridable=False,
                window_status=WindowStatus.ACTIVE,
                effective_from_utc=ref_dt.isoformat(),
                effective_to_utc=None,
                regulation_ref="Policy Min Colorfastness Floor",
                fastness_breached=True,
                reason=f"reported fastness {reported_fastness:.1f} below policy floor {min_global_fastness:.1f}",
            )
        )

    ordered_hits = _sort_hits_deterministic(active_hits)
    hard_blocks = [hit for hit in ordered_hits if hit.action == "HARD_BLOCK"]
    allow_overrides = [hit for hit in ordered_hits if hit.action == "ALLOW_OVERRIDE"]
    quarantines = [hit for hit in ordered_hits if hit.action == "QUARANTINE"]
    warns = [hit for hit in ordered_hits if hit.action == "WARN"]

    winning_hit: RuleEvaluationHit | None = None
    suppressed: list[RuleEvaluationHit] = []
    verdict = ComplianceVerdict.PASS

    if hard_blocks:
        # TRAP-19: HARD_BLOCK carcinogenic aromatic amines cannot be masked by ALLOW_OVERRIDE or WARN.
        winning_hit = hard_blocks[0]
        verdict = ComplianceVerdict.BLOCKED
        if allow_overrides and (hard_block_locked or winning_hit.non_overridable):
            audit_notes.append(
                f"OVERRIDE_DENIED:{allow_overrides[0].rule_id}_BLOCKED_BY_{winning_hit.rule_id}"
            )
        suppressed = [hit for hit in ordered_hits if hit.rule_id != winning_hit.rule_id]
    elif allow_overrides:
        top_override = allow_overrides[0]
        blocking_quarantines = [hit for hit in quarantines if hit.priority > top_override.priority]
        if blocking_quarantines:
            winning_hit = blocking_quarantines[0]
            verdict = ComplianceVerdict.QUARANTINE
            suppressed = [hit for hit in ordered_hits if hit.rule_id != winning_hit.rule_id]
        else:
            winning_hit = top_override
            verdict = ComplianceVerdict.PASS
            suppressed = [hit for hit in ordered_hits if hit.rule_id != winning_hit.rule_id]
            if quarantines or warns:
                audit_notes.append(f"OVERRIDE_APPLIED:{top_override.rule_id}")
    elif quarantines:
        winning_hit = quarantines[0]
        verdict = ComplianceVerdict.QUARANTINE
        suppressed = [hit for hit in ordered_hits if hit.rule_id != winning_hit.rule_id]
    elif warns:
        winning_hit = warns[0]
        verdict = ComplianceVerdict.WARN
        suppressed = [hit for hit in ordered_hits if hit.rule_id != winning_hit.rule_id]

    blocked = verdict is ComplianceVerdict.BLOCKED
    blocked_terms = tuple(
        sorted({hit.dye_keyword for hit in ordered_hits if hit.action in {"HARD_BLOCK", "QUARANTINE"}})
        if verdict in {ComplianceVerdict.BLOCKED, ComplianceVerdict.QUARANTINE}
        else ()
    )
    ticket_seed = f"{snapshot.edition_id}|{ref_dt.isoformat()}|{normalized_query}|{verdict.value}"
    ticket_id = "AZO-" + hashlib.sha256(ticket_seed.encode("utf-8")).hexdigest()[:12].upper()

    return AzoBlockTicket(
        ticket_id=ticket_id,
        edition_id=snapshot.edition_id,
        evaluated_at_utc=ref_dt.isoformat(),
        verdict=verdict,
        blocked=blocked,
        winning_rule_id=None if winning_hit is None else winning_hit.rule_id,
        blocked_terms=blocked_terms,
        active_hits=tuple(ordered_hits),
        suppressed_hits=tuple(suppressed),
        window_skipped_hits=tuple(window_skipped),
        fastness_violation=fastness_violation,
        reported_fastness=reported_fastness,
        audit_notes=tuple(audit_notes),
    )
