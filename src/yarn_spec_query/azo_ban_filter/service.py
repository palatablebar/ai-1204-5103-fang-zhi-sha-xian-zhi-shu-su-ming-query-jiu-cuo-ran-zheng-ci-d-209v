"""Service facade for M4 azo dye ban and colorfastness compliance evaluation."""

from __future__ import annotations

from typing import Any

from yarn_spec_query.azo_ban_filter.compliance_gate import (
    check_effective_window,
    evaluate_azo_compliance,
    parse_utc_timestamp,
)
from yarn_spec_query.azo_ban_filter.contracts import AzoBlockTicket, ComplianceVerdict
from yarn_spec_query.dye_vocab_registry.contracts import EditionSnapshot


class AzoBanFilterService:
    """Inspects queries against edition-scoped banned azo dye and fastness compliance rules."""

    def __init__(self, policy_cfg: dict[str, Any] | None = None) -> None:
        cfg = policy_cfg or {}
        self._azo_cfg = dict(cfg.get("azo_compliance") or {})
        self._inspected_total = 0
        self._blocked_total = 0
        self._quarantined_total = 0

    def update_policy(self, policy_cfg: dict[str, Any]) -> None:
        """Update compliance precedence and colorfastness floor configuration."""
        self._azo_cfg = dict(policy_cfg.get("azo_compliance") or {})

    def inspect(
        self,
        normalized_query: str,
        snapshot: EditionSnapshot,
        reference_utc_iso: str | None = None,
        reported_fastness: float | None = None,
    ) -> AzoBlockTicket:
        """Evaluate dye compliance rules and emit a deterministic AzoBlockTicket."""
        ticket = evaluate_azo_compliance(
            normalized_query=normalized_query,
            snapshot=snapshot,
            azo_cfg=self._azo_cfg,
            reference_utc_iso=reference_utc_iso,
            reported_fastness=reported_fastness,
        )
        self._inspected_total += 1
        if ticket.verdict is ComplianceVerdict.BLOCKED:
            self._blocked_total += 1
        elif ticket.verdict is ComplianceVerdict.QUARANTINE:
            self._quarantined_total += 1
        return ticket

    def check_rule_active(
        self,
        effective_from: str,
        effective_to: str | None,
        reference_utc_iso: str,
    ) -> str:
        """Helper exposing UTC half-open window classification for diagnostics."""
        ref_dt = parse_utc_timestamp(reference_utc_iso)
        status, _start_iso, _end_iso = check_effective_window(ref_dt, effective_from, effective_to)
        return status.value

    def stats(self) -> dict[str, int]:
        return {
            "inspected_total": self._inspected_total,
            "blocked_total": self._blocked_total,
            "quarantined_total": self._quarantined_total,
        }
