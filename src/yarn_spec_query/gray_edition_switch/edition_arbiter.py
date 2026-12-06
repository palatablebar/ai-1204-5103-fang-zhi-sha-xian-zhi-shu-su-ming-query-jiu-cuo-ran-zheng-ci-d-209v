"""SQLite WAL optimistic-lock CAS arbiter and deterministic hash-bucket router (TRAP-26)."""

from __future__ import annotations

import hashlib
import uuid
from typing import Any

from yarn_spec_query.core.dye_wal_db import DyeWalDatabase, utc_now_iso
from yarn_spec_query.gray_edition_switch.contracts import (
    EditionRoutingState,
    RoutingDecision,
    SwitchOutcome,
    SwitchReceipt,
)


def compute_canary_bucket(tenant_id: str, query_key: str) -> int:
    """Compute a deterministic hash bucket in [0, 99] for gray traffic splitting."""
    digest = hashlib.sha256(f"{tenant_id.strip()}|{query_key.strip()}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % 100


class EditionCasArbiter:
    """Executes atomic BEGIN IMMEDIATE CAS transitions on edition_routing_state (TRAP-26)."""

    def __init__(self, db: DyeWalDatabase, switch_cfg: dict[str, Any] | None = None) -> None:
        self._db = db
        self._cfg = dict(switch_cfg or {})

    def fetch_state(self, slot_name: str = "default") -> EditionRoutingState:
        with self._db.read_connection() as conn:
            row = conn.execute(
                """
                SELECT slot_name, stable_edition_id, gray_edition_id,
                       gray_traffic_pct, cas_version, updated_by, updated_at
                FROM edition_routing_state
                WHERE slot_name = ?
                """,
                (slot_name,),
            ).fetchone()
        if row is None:
            raise KeyError(f"Routing slot does not exist: {slot_name}")
        return EditionRoutingState(
            slot_name=str(row["slot_name"]),
            stable_edition_id=str(row["stable_edition_id"]),
            gray_edition_id=None if row["gray_edition_id"] is None else str(row["gray_edition_id"]),
            gray_traffic_pct=int(row["gray_traffic_pct"]),
            cas_version=int(row["cas_version"]),
            updated_by=str(row["updated_by"]),
            updated_at=str(row["updated_at"]),
        )

    def route_query(
        self,
        tenant_id: str,
        query_key: str,
        slot_name: str = "default",
        force_slot: str | None = None,
    ) -> RoutingDecision:
        """Select stable or gray edition deterministically based on routing state and hash bucket."""
        state = self.fetch_state(slot_name)
        bucket = compute_canary_bucket(tenant_id, query_key)
        if force_slot == "gray" and state.gray_edition_id is not None:
            return RoutingDecision(
                edition_id=state.gray_edition_id,
                edition_slot="gray",
                hash_bucket=bucket,
                gray_traffic_pct=state.gray_traffic_pct,
                cas_version=state.cas_version,
                forced=True,
            )
        if force_slot == "stable":
            return RoutingDecision(
                edition_id=state.stable_edition_id,
                edition_slot="stable",
                hash_bucket=bucket,
                gray_traffic_pct=state.gray_traffic_pct,
                cas_version=state.cas_version,
                forced=True,
            )
        if state.gray_edition_id is not None and bucket < state.gray_traffic_pct:
            return RoutingDecision(
                edition_id=state.gray_edition_id,
                edition_slot="gray",
                hash_bucket=bucket,
                gray_traffic_pct=state.gray_traffic_pct,
                cas_version=state.cas_version,
                forced=False,
            )
        return RoutingDecision(
            edition_id=state.stable_edition_id,
            edition_slot="stable",
            hash_bucket=bucket,
            gray_traffic_pct=state.gray_traffic_pct,
            cas_version=state.cas_version,
            forced=False,
        )

    def _record_audit(self, conn: Any, receipt: SwitchReceipt) -> None:
        conn.execute(
            """
            INSERT INTO edition_switch_audit (
                switch_id, prev_stable_id, next_stable_id, prev_gray_id, next_gray_id,
                prev_gray_pct, next_gray_pct, cas_version_before, cas_version_after,
                operator, reason, outcome, switched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                receipt.switch_id,
                receipt.prev_stable_id,
                receipt.next_stable_id,
                receipt.prev_gray_id,
                receipt.next_gray_id,
                receipt.prev_gray_pct,
                receipt.next_gray_pct,
                receipt.cas_version_before,
                receipt.cas_version_after,
                receipt.operator,
                receipt.reason,
                receipt.outcome.value,
                receipt.switched_at,
            ),
        )

    def _edition_exists(self, conn: Any, edition_id: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM dictionary_editions WHERE edition_id = ?",
            (edition_id,),
        ).fetchone()
        return row is not None

    def apply_gray_percentage_cas(
        self,
        expected_cas_version: int,
        new_gray_pct: int,
        operator: str,
        reason: str,
        gray_edition_id: str | None = None,
        slot_name: str = "default",
    ) -> SwitchReceipt:
        """Atomically adjust gray traffic percentage or gray target under strict CAS lock (TRAP-26)."""
        min_pct = int(self._cfg.get("min_gray_pct", 0))
        max_pct = int(self._cfg.get("max_gray_pct", 100))
        now = utc_now_iso()
        switch_id = f"SW-{uuid.uuid4().hex[:12].upper()}"

        with self._db.immediate_transaction() as conn:
            row = conn.execute(
                """
                SELECT stable_edition_id, gray_edition_id, gray_traffic_pct, cas_version
                FROM edition_routing_state
                WHERE slot_name = ?
                """,
                (slot_name,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Routing slot does not exist: {slot_name}")

            cur_stable = str(row["stable_edition_id"])
            cur_gray = None if row["gray_edition_id"] is None else str(row["gray_edition_id"])
            cur_pct = int(row["gray_traffic_pct"])
            cur_cas = int(row["cas_version"])
            target_gray = cur_gray if gray_edition_id is None else gray_edition_id

            if not (min_pct <= new_gray_pct <= max_pct):
                receipt = SwitchReceipt(
                    switch_id=switch_id,
                    applied=False,
                    outcome=SwitchOutcome.REJECTED_INVALID_PCT,
                    cas_version_before=cur_cas,
                    cas_version_after=cur_cas,
                    prev_stable_id=cur_stable,
                    next_stable_id=cur_stable,
                    prev_gray_id=cur_gray,
                    next_gray_id=cur_gray,
                    prev_gray_pct=cur_pct,
                    next_gray_pct=cur_pct,
                    operator=operator,
                    reason=f"{reason} (invalid gray pct {new_gray_pct})",
                    switched_at=now,
                )
                self._record_audit(conn, receipt)
                return receipt

            if target_gray is not None and not self._edition_exists(conn, target_gray):
                receipt = SwitchReceipt(
                    switch_id=switch_id,
                    applied=False,
                    outcome=SwitchOutcome.REJECTED_UNKNOWN_EDITION,
                    cas_version_before=cur_cas,
                    cas_version_after=cur_cas,
                    prev_stable_id=cur_stable,
                    next_stable_id=cur_stable,
                    prev_gray_id=cur_gray,
                    next_gray_id=cur_gray,
                    prev_gray_pct=cur_pct,
                    next_gray_pct=cur_pct,
                    operator=operator,
                    reason=f"{reason} (unknown edition {target_gray})",
                    switched_at=now,
                )
                self._record_audit(conn, receipt)
                return receipt

            cursor = conn.execute(
                """
                UPDATE edition_routing_state
                SET gray_edition_id = ?, gray_traffic_pct = ?, cas_version = cas_version + 1,
                    updated_by = ?, updated_at = ?
                WHERE slot_name = ? AND cas_version = ?
                """,
                (target_gray, int(new_gray_pct), operator, now, slot_name, int(expected_cas_version)),
            )
            if cursor.rowcount == 0:
                receipt = SwitchReceipt(
                    switch_id=switch_id,
                    applied=False,
                    outcome=SwitchOutcome.CONFLICT_STALE_CAS,
                    cas_version_before=cur_cas,
                    cas_version_after=cur_cas,
                    prev_stable_id=cur_stable,
                    next_stable_id=cur_stable,
                    prev_gray_id=cur_gray,
                    next_gray_id=cur_gray,
                    prev_gray_pct=cur_pct,
                    next_gray_pct=cur_pct,
                    operator=operator,
                    reason=f"{reason} (expected cas={expected_cas_version}, actual={cur_cas})",
                    switched_at=now,
                )
                self._record_audit(conn, receipt)
                return receipt

            receipt = SwitchReceipt(
                switch_id=switch_id,
                applied=True,
                outcome=SwitchOutcome.APPLIED,
                cas_version_before=cur_cas,
                cas_version_after=cur_cas + 1,
                prev_stable_id=cur_stable,
                next_stable_id=cur_stable,
                prev_gray_id=cur_gray,
                next_gray_id=target_gray,
                prev_gray_pct=cur_pct,
                next_gray_pct=int(new_gray_pct),
                operator=operator,
                reason=reason,
                switched_at=now,
            )
            self._record_audit(conn, receipt)
            return receipt

    def promote_gray_cas(
        self,
        expected_cas_version: int,
        operator: str,
        reason: str,
        slot_name: str = "default",
        bypass_canary_check: bool = False,
    ) -> SwitchReceipt:
        """Atomically promote gray edition to stable using Compare-And-Swap (TRAP-26)."""
        require_canary = bool(self._cfg.get("require_canary_before_full_promote", True))
        now = utc_now_iso()
        switch_id = f"PROM-{uuid.uuid4().hex[:12].upper()}"

        with self._db.immediate_transaction() as conn:
            row = conn.execute(
                """
                SELECT stable_edition_id, gray_edition_id, gray_traffic_pct, cas_version
                FROM edition_routing_state
                WHERE slot_name = ?
                """,
                (slot_name,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Routing slot does not exist: {slot_name}")

            cur_stable = str(row["stable_edition_id"])
            cur_gray = None if row["gray_edition_id"] is None else str(row["gray_edition_id"])
            cur_pct = int(row["gray_traffic_pct"])
            cur_cas = int(row["cas_version"])

            if cur_cas != int(expected_cas_version):
                receipt = SwitchReceipt(
                    switch_id=switch_id,
                    applied=False,
                    outcome=SwitchOutcome.CONFLICT_STALE_CAS,
                    cas_version_before=cur_cas,
                    cas_version_after=cur_cas,
                    prev_stable_id=cur_stable,
                    next_stable_id=cur_stable,
                    prev_gray_id=cur_gray,
                    next_gray_id=cur_gray,
                    prev_gray_pct=cur_pct,
                    next_gray_pct=cur_pct,
                    operator=operator,
                    reason=f"{reason} (expected cas={expected_cas_version}, actual={cur_cas})",
                    switched_at=now,
                )
                self._record_audit(conn, receipt)
                return receipt

            if cur_gray is None:
                receipt = SwitchReceipt(
                    switch_id=switch_id,
                    applied=False,
                    outcome=SwitchOutcome.REJECTED_NO_GRAY,
                    cas_version_before=cur_cas,
                    cas_version_after=cur_cas,
                    prev_stable_id=cur_stable,
                    next_stable_id=cur_stable,
                    prev_gray_id=None,
                    next_gray_id=None,
                    prev_gray_pct=cur_pct,
                    next_gray_pct=cur_pct,
                    operator=operator,
                    reason=f"{reason} (no gray edition staged)",
                    switched_at=now,
                )
                self._record_audit(conn, receipt)
                return receipt

            if require_canary and not bypass_canary_check and cur_pct <= 0:
                receipt = SwitchReceipt(
                    switch_id=switch_id,
                    applied=False,
                    outcome=SwitchOutcome.REJECTED_NO_CANARY,
                    cas_version_before=cur_cas,
                    cas_version_after=cur_cas,
                    prev_stable_id=cur_stable,
                    next_stable_id=cur_stable,
                    prev_gray_id=cur_gray,
                    next_gray_id=cur_gray,
                    prev_gray_pct=cur_pct,
                    next_gray_pct=cur_pct,
                    operator=operator,
                    reason=f"{reason} (gray traffic must exceed 0% before promotion)",
                    switched_at=now,
                )
                self._record_audit(conn, receipt)
                return receipt

            cursor = conn.execute(
                """
                UPDATE edition_routing_state
                SET stable_edition_id = ?, gray_edition_id = NULL, gray_traffic_pct = 0,
                    cas_version = cas_version + 1, updated_by = ?, updated_at = ?
                WHERE slot_name = ? AND cas_version = ?
                """,
                (cur_gray, operator, now, slot_name, int(expected_cas_version)),
            )
            if cursor.rowcount == 0:
                receipt = SwitchReceipt(
                    switch_id=switch_id,
                    applied=False,
                    outcome=SwitchOutcome.CONFLICT_STALE_CAS,
                    cas_version_before=cur_cas,
                    cas_version_after=cur_cas,
                    prev_stable_id=cur_stable,
                    next_stable_id=cur_stable,
                    prev_gray_id=cur_gray,
                    next_gray_id=cur_gray,
                    prev_gray_pct=cur_pct,
                    next_gray_pct=cur_pct,
                    operator=operator,
                    reason=f"{reason} (CAS race detected)",
                    switched_at=now,
                )
                self._record_audit(conn, receipt)
                return receipt

            conn.execute(
                "UPDATE dictionary_editions SET status = 'SUPERSEDED', edition_slot = 'archived' WHERE edition_id = ?",
                (cur_stable,),
            )
            conn.execute(
                "UPDATE dictionary_editions SET status = 'ACTIVE', edition_slot = 'stable' WHERE edition_id = ?",
                (cur_gray,),
            )

            receipt = SwitchReceipt(
                switch_id=switch_id,
                applied=True,
                outcome=SwitchOutcome.APPLIED,
                cas_version_before=cur_cas,
                cas_version_after=cur_cas + 1,
                prev_stable_id=cur_stable,
                next_stable_id=cur_gray,
                prev_gray_id=cur_gray,
                next_gray_id=None,
                prev_gray_pct=cur_pct,
                next_gray_pct=0,
                operator=operator,
                reason=reason,
                switched_at=now,
            )
            self._record_audit(conn, receipt)
            return receipt

    def rollback_edition_cas(
        self,
        expected_cas_version: int,
        target_edition_id: str,
        operator: str,
        reason: str,
        slot_name: str = "default",
    ) -> SwitchReceipt:
        """Atomically roll back stable pointer to a known previous edition under CAS lock."""
        now = utc_now_iso()
        switch_id = f"RBK-{uuid.uuid4().hex[:12].upper()}"

        with self._db.immediate_transaction() as conn:
            row = conn.execute(
                """
                SELECT stable_edition_id, gray_edition_id, gray_traffic_pct, cas_version
                FROM edition_routing_state
                WHERE slot_name = ?
                """,
                (slot_name,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Routing slot does not exist: {slot_name}")

            cur_stable = str(row["stable_edition_id"])
            cur_gray = None if row["gray_edition_id"] is None else str(row["gray_edition_id"])
            cur_pct = int(row["gray_traffic_pct"])
            cur_cas = int(row["cas_version"])

            if not self._edition_exists(conn, target_edition_id):
                receipt = SwitchReceipt(
                    switch_id=switch_id,
                    applied=False,
                    outcome=SwitchOutcome.REJECTED_UNKNOWN_EDITION,
                    cas_version_before=cur_cas,
                    cas_version_after=cur_cas,
                    prev_stable_id=cur_stable,
                    next_stable_id=cur_stable,
                    prev_gray_id=cur_gray,
                    next_gray_id=cur_gray,
                    prev_gray_pct=cur_pct,
                    next_gray_pct=cur_pct,
                    operator=operator,
                    reason=f"{reason} (unknown target {target_edition_id})",
                    switched_at=now,
                )
                self._record_audit(conn, receipt)
                return receipt

            cursor = conn.execute(
                """
                UPDATE edition_routing_state
                SET stable_edition_id = ?, gray_edition_id = ?, gray_traffic_pct = 0,
                    cas_version = cas_version + 1, updated_by = ?, updated_at = ?
                WHERE slot_name = ? AND cas_version = ?
                """,
                (target_edition_id, cur_stable, operator, now, slot_name, int(expected_cas_version)),
            )
            if cursor.rowcount == 0:
                receipt = SwitchReceipt(
                    switch_id=switch_id,
                    applied=False,
                    outcome=SwitchOutcome.CONFLICT_STALE_CAS,
                    cas_version_before=cur_cas,
                    cas_version_after=cur_cas,
                    prev_stable_id=cur_stable,
                    next_stable_id=cur_stable,
                    prev_gray_id=cur_gray,
                    next_gray_id=cur_gray,
                    prev_gray_pct=cur_pct,
                    next_gray_pct=cur_pct,
                    operator=operator,
                    reason=f"{reason} (expected cas={expected_cas_version}, actual={cur_cas})",
                    switched_at=now,
                )
                self._record_audit(conn, receipt)
                return receipt

            conn.execute(
                "UPDATE dictionary_editions SET status = 'ACTIVE', edition_slot = 'stable' WHERE edition_id = ?",
                (target_edition_id,),
            )
            conn.execute(
                "UPDATE dictionary_editions SET status = 'GRAY_CANARY', edition_slot = 'gray' WHERE edition_id = ?",
                (cur_stable,),
            )

            receipt = SwitchReceipt(
                switch_id=switch_id,
                applied=True,
                outcome=SwitchOutcome.APPLIED,
                cas_version_before=cur_cas,
                cas_version_after=cur_cas + 1,
                prev_stable_id=cur_stable,
                next_stable_id=target_edition_id,
                prev_gray_id=cur_gray,
                next_gray_id=cur_stable,
                prev_gray_pct=cur_pct,
                next_gray_pct=0,
                operator=operator,
                reason=reason,
                switched_at=now,
            )
            self._record_audit(conn, receipt)
            return receipt

    def list_audit(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT switch_id, prev_stable_id, next_stable_id, prev_gray_id, next_gray_id,
                       prev_gray_pct, next_gray_pct, cas_version_before, cas_version_after,
                       operator, reason, outcome, switched_at
                FROM edition_switch_audit
                ORDER BY rowid DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        return [dict(row) for row in rows]
