from decimal import Decimal
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.models import Withdrawal, WithdrawalStatus, LedgerEntryType
from app.services.ledger_service import LedgerService
from app.services.sale_service import SaleService
from app.exceptions import (
    InsufficientBalance,
    WithdrawalCooldownActive,
    WithdrawalNotFound,
    InvalidWithdrawalStatusTransition,
)

COOLDOWN = timedelta(hours=24)

# Terminal states that free the user to withdraw again immediately -
# this is what implements "Failed Payout Recovery" (Question 2).
_NON_BLOCKING_STATUSES = {
    WithdrawalStatus.FAILED,
    WithdrawalStatus.CANCELLED,
    WithdrawalStatus.REJECTED,
}


class WithdrawalService:
    def __init__(self, db: Session):
        self.db = db
        self.ledger = LedgerService(db)
        self.sales = SaleService(db)

    def _latest_blocking_withdrawal(self, user_id: str) -> Withdrawal | None:
        """
        The 24h cooldown only considers withdrawals that are
        INITIATED or COMPLETED. A withdrawal that ended in
        FAILED/CANCELLED/REJECTED never happened from the user's
        point of view, so it must not count against the cooldown -
        that is exactly what "allow the user to initiate another
        withdrawal for that amount" means.
        """
        return (
            self.db.query(Withdrawal)
            .filter(
                Withdrawal.user_id == user_id,
                Withdrawal.status.in_([WithdrawalStatus.INITIATED, WithdrawalStatus.COMPLETED]),
            )
            .order_by(Withdrawal.created_at.desc())
            .first()
        )

    def initiate(self, user_id: str, amount: Decimal) -> Withdrawal:
        if amount <= 0:
            raise InsufficientBalance("Withdrawal amount must be positive")

        user = self.sales.get_user(user_id)

        blocking = self._latest_blocking_withdrawal(user_id)
        if blocking is not None:
            blocking_created_at = blocking.created_at
            if blocking_created_at.tzinfo is None:
                # SQLite (unlike Postgres) doesn't round-trip tzinfo
                # through DateTime(timezone=True); everything we
                # write is UTC, so it's safe to reattach it here.
                blocking_created_at = blocking_created_at.replace(tzinfo=timezone.utc)
            elapsed = datetime.now(timezone.utc) - blocking_created_at
            if elapsed < COOLDOWN:
                raise WithdrawalCooldownActive((COOLDOWN - elapsed).total_seconds())

        if user.withdrawable_balance < amount:
            raise InsufficientBalance(
                f"Requested {amount} exceeds withdrawable balance {user.withdrawable_balance}"
            )

        withdrawal = Withdrawal(user_id=user.id, amount=amount, status=WithdrawalStatus.INITIATED)
        self.db.add(withdrawal)
        self.db.flush()

        # Reserve the funds immediately so the same balance can't be
        # withdrawn twice while this withdrawal is in flight.
        self.ledger.post(
            user, LedgerEntryType.WITHDRAWAL_DEBIT, -amount,
            withdrawal_id=withdrawal.id, note="withdrawal initiated",
        )
        user.last_withdrawal_at = withdrawal.created_at
        self.db.add(user)
        self.db.flush()
        return withdrawal

    def update_status(self, withdrawal_id: str, new_status: WithdrawalStatus) -> Withdrawal:
        withdrawal = self.db.get(Withdrawal, withdrawal_id)
        if withdrawal is None:
            raise WithdrawalNotFound(f"Withdrawal {withdrawal_id} not found")
        if withdrawal.status != WithdrawalStatus.INITIATED:
            raise InvalidWithdrawalStatusTransition(
                f"Withdrawal {withdrawal_id} is already {withdrawal.status.value}"
            )

        user = self.sales.get_user(withdrawal.user_id)

        if new_status in _NON_BLOCKING_STATUSES:
            # Failed Payout Recovery: credit the amount straight back
            # into the withdrawable balance.
            self.ledger.post(
                user, LedgerEntryType.WITHDRAWAL_REVERSAL, withdrawal.amount,
                withdrawal_id=withdrawal.id,
                note=f"withdrawal {new_status.value}, reversed",
            )
        elif new_status != WithdrawalStatus.COMPLETED:
            raise InvalidWithdrawalStatusTransition(f"Unsupported target status {new_status}")

        withdrawal.status = new_status
        self.db.add(withdrawal)
        self.db.flush()
        return withdrawal