from decimal import Decimal
from sqlalchemy.orm import Session

from app.models import LedgerEntry, LedgerEntryType, User


class LedgerService:
    """
    Every balance mutation in the system goes through `post()`. This
    keeps `User.withdrawable_balance` (fast, cached) and the
    `ledger_entries` table (slow, authoritative, auditable) always
    consistent, and gives us a single place to reason about
    correctness instead of scattering `user.balance += x` across
    services.
    """

    def __init__(self, db: Session):
        self.db = db

    def post(
        self,
        user: User,
        entry_type: LedgerEntryType,
        amount: Decimal,
        sale_id: str | None = None,
        withdrawal_id: str | None = None,
        note: str | None = None,
    ) -> LedgerEntry:
        entry = LedgerEntry(
            user_id=user.id,
            entry_type=entry_type,
            amount=amount,
            sale_id=sale_id,
            withdrawal_id=withdrawal_id,
            note=note,
        )
        user.withdrawable_balance = (user.withdrawable_balance or Decimal("0")) + amount
        self.db.add(entry)
        self.db.add(user)
        return entry

    def balance_from_ledger(self, user_id: str) -> Decimal:
        """Recompute balance straight from the audit trail. Used for
        reconciliation/testing to detect drift in the materialized column."""
        rows = self.db.query(LedgerEntry).filter(LedgerEntry.user_id == user_id).all()
        return sum((r.amount for r in rows), Decimal("0"))