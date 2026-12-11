from __future__ import annotations

from decimal import Decimal

import pytest

from ledger.config.ruleset import ApprovalRules
from ledger.contracts.store import (
    ExportKind,
    ProposalState,
    check_transition,
    export_idempotency_key,
    requires_two_approvals,
)
from ledger.domain import Adjustment, AdjustmentKind, Explanation, PatternKind, Proposal
from ledger.errors import ConflictError
from ledger.money import Money


def _proposal(amount_minor: int, currency: str = "USD", *, writeoff: bool = False) -> Proposal:
    adjustments = (
        (Adjustment(AdjustmentKind.SHORT_PAY_WRITEOFF, "r/w", Money(100, currency), "w"),)
        if writeoff
        else ()
    )
    return Proposal(
        proposal_id="prop_x",
        txn_id="txn_x",
        txn_version="v",
        txn_amount=Money(amount_minor, currency),
        kind=PatternKind.ONE_TO_ONE,
        allocations=(),
        adjustments=adjustments,
        score_millibits=1,
        margin_millibits=1,
        explanation=Explanation(headline="h", terms=()),
    )


def test_four_eyes_threshold_and_writeoffs() -> None:
    rules = ApprovalRules(four_eyes_threshold={"USD": Decimal("10000.00")})
    assert not requires_two_approvals(_proposal(999_999), rules)
    assert requires_two_approvals(_proposal(1_000_000), rules)
    assert requires_two_approvals(_proposal(-1_000_000), rules)  # payments out as well
    assert requires_two_approvals(_proposal(500, writeoff=True), rules)
    assert requires_two_approvals(_proposal(500, "EUR"), rules)  # no threshold: fail safe
    relaxed = ApprovalRules(
        four_eyes_threshold={"USD": Decimal("10000.00")}, four_eyes_for_writeoffs=False
    )
    assert not requires_two_approvals(_proposal(500, writeoff=True), relaxed)


def test_idempotency_key_is_stable_and_bounded() -> None:
    key = export_idempotency_key("2f1c", ExportKind.QBO_API)
    assert key == export_idempotency_key("2f1c", ExportKind.QBO_API)
    assert key != export_idempotency_key("2f1c", ExportKind.FILE)
    assert len(key) <= 50


def test_transitions() -> None:
    check_transition(ProposalState.OPEN, ProposalState.APPROVED)
    with pytest.raises(ConflictError):
        check_transition(ProposalState.POSTED, ProposalState.OPEN)
