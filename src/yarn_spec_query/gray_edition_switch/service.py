"""Service facade for M6 gray edition switching and registry cache synchronization."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from yarn_spec_query.core.dye_wal_db import DyeWalDatabase
from yarn_spec_query.dye_vocab_registry.service import DyeVocabRegistryService
from yarn_spec_query.gray_edition_switch.contracts import (
    EditionRoutingState,
    RoutingDecision,
    StaleEditionConflictError,
    SwitchOutcome,
    SwitchReceipt,
)
from yarn_spec_query.gray_edition_switch.edition_arbiter import EditionCasArbiter


class GrayEditionSwitchService:
    """Coordinates CAS-guarded gray/stable dictionary switches and invalidates M3 snapshot cache."""

    def __init__(
        self,
        db: DyeWalDatabase,
        vocab_registry: DyeVocabRegistryService,
        policy_cfg: dict[str, Any] | None = None,
    ) -> None:
        cfg = policy_cfg or {}
        self._registry = vocab_registry
        self._arbiter = EditionCasArbiter(db=db, switch_cfg=cfg.get("gray_switch") or {})

    def current_state(self, slot_name: str = "default") -> EditionRoutingState:
        return self._arbiter.fetch_state(slot_name=slot_name)

    def resolve_edition(
        self,
        tenant_id: str,
        query_key: str,
        slot_name: str = "default",
        force_slot: str | None = None,
    ) -> RoutingDecision:
        return self._arbiter.route_query(
            tenant_id=tenant_id,
            query_key=query_key,
            slot_name=slot_name,
            force_slot=force_slot,
        )

    def set_gray_traffic(
        self,
        expected_cas_version: int,
        new_gray_pct: int,
        operator: str,
        reason: str,
        gray_edition_id: str | None = None,
        slot_name: str = "default",
        raise_on_conflict: bool = False,
    ) -> SwitchReceipt:
        receipt = self._arbiter.apply_gray_percentage_cas(
            expected_cas_version=expected_cas_version,
            new_gray_pct=new_gray_pct,
            operator=operator,
            reason=reason,
            gray_edition_id=gray_edition_id,
            slot_name=slot_name,
        )
        if receipt.applied:
            evicted = self._registry.invalidate_cache("GRAY_TRAFFIC_UPDATED")
            return replace(receipt, cache_entries_invalidated=evicted)
        if raise_on_conflict and receipt.outcome is SwitchOutcome.CONFLICT_STALE_CAS:
            raise StaleEditionConflictError(expected_cas_version, receipt.cas_version_before, slot_name)
        return receipt

    def promote_gray_to_stable(
        self,
        expected_cas_version: int,
        operator: str,
        reason: str,
        slot_name: str = "default",
        bypass_canary_check: bool = False,
        raise_on_conflict: bool = False,
    ) -> SwitchReceipt:
        receipt = self._arbiter.promote_gray_cas(
            expected_cas_version=expected_cas_version,
            operator=operator,
            reason=reason,
            slot_name=slot_name,
            bypass_canary_check=bypass_canary_check,
        )
        if receipt.applied:
            evicted = self._registry.invalidate_cache("GRAY_PROMOTED_TO_STABLE")
            return replace(receipt, cache_entries_invalidated=evicted)
        if raise_on_conflict and receipt.outcome is SwitchOutcome.CONFLICT_STALE_CAS:
            raise StaleEditionConflictError(expected_cas_version, receipt.cas_version_before, slot_name)
        return receipt

    def rollback_to_edition(
        self,
        expected_cas_version: int,
        target_edition_id: str,
        operator: str,
        reason: str,
        slot_name: str = "default",
        raise_on_conflict: bool = False,
    ) -> SwitchReceipt:
        receipt = self._arbiter.rollback_edition_cas(
            expected_cas_version=expected_cas_version,
            target_edition_id=target_edition_id,
            operator=operator,
            reason=reason,
            slot_name=slot_name,
        )
        if receipt.applied:
            evicted = self._registry.invalidate_cache("EDITION_ROLLED_BACK")
            return replace(receipt, cache_entries_invalidated=evicted)
        if raise_on_conflict and receipt.outcome is SwitchOutcome.CONFLICT_STALE_CAS:
            raise StaleEditionConflictError(expected_cas_version, receipt.cas_version_before, slot_name)
        return receipt

    def switch_history(self, limit: int = 20) -> list[dict[str, Any]]:
        return self._arbiter.list_audit(limit=limit)
