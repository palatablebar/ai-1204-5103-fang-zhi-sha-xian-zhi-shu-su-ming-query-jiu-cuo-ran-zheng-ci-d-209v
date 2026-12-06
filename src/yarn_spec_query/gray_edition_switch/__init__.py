"""M6: Gray dictionary edition router with optimistic-lock CAS switching and audit trail."""

from yarn_spec_query.gray_edition_switch.contracts import (
    EditionRoutingState,
    RoutingDecision,
    StaleEditionConflictError,
    SwitchOutcome,
    SwitchReceipt,
)
from yarn_spec_query.gray_edition_switch.service import GrayEditionSwitchService

__all__ = [
    "EditionRoutingState",
    "GrayEditionSwitchService",
    "RoutingDecision",
    "StaleEditionConflictError",
    "SwitchOutcome",
    "SwitchReceipt",
]
