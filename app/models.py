"""
ORM models.

Design notes (see LLD.md for full rationale):

- Money is stored as Numeric(12, 2) and handled via Python's Decimal
  everywhere in the service layer, never float, to avoid rounding
  drift across thousands of advance-payout calculations.

- `ledger_entries` is the single source of truth for a user's
  balance. `users.withdrawable_balance` is a materialized/cached
  column kept in sync inside the same DB transaction as each ledger
  write, so reads stay O(1) but the ledger can always be replayed to
  audit or repair it.

- Idempotency for advance payouts is enforced at the schema level:
  `advance_payouts.sale_id` is UNIQUE, so even if the advance-payout
  batch job is triggered twice (or runs concurrently across two
  workers), the second attempt fails the unique constraint instead
  of double-crediting the user.
"""
import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    Column, String, Numeric, DateTime, ForeignKey, Enum as SAEnum, Index
)
from sqlalchemy.orm import relationship

from app.database import Base


def _uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(timezone.utc)


class SaleStatus(str, enum.Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class WithdrawalStatus(str, enum.Enum):
    INITIATED = "initiated"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    REJECTED = "rejected"


class LedgerEntryType(str, enum.Enum):
    ADVANCE_PAYOUT = "advance_payout"          # + credit when advance paid
    FINAL_SETTLEMENT = "final_settlement"        # +/- on reconciliation
    WITHDRAWAL_DEBIT = "withdrawal_debit"         # - when withdrawal initiated
    WITHDRAWAL_REVERSAL = "withdrawal_reversal"   # + when withdrawal fails/cancelled/rejected


class User(Base):
    __tablename__ = "users"

    id = Column(String, primary_key=True, default=_uuid)
    name = Column(String, nullable=False)

    # Materialized balance, always updated inside the same transaction
    # as the ledger entry that changes it. Source of truth = ledger sum.
    withdrawable_balance = Column(Numeric(12, 2), nullable=False, default=0)

    # Used to enforce "one withdrawal per 24h". Only updated on
    # successful *initiation* of a withdrawal that is not immediately
    # known to have failed - see WithdrawalService.
    last_withdrawal_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), default=_now)

    sales = relationship("Sale", back_populates="user")
    withdrawals = relationship("Withdrawal", back_populates="user")
    ledger_entries = relationship("LedgerEntry", back_populates="user")


class Sale(Base):
    __tablename__ = "sales"

    id = Column(String, primary_key=True, default=_uuid)
    user_id = Column(String, ForeignKey("users.id"), nullable=False)
    brand = Column(String, nullable=False)
    status = Column(SAEnum(SaleStatus), nullable=False, default=SaleStatus.PENDING)
    earning = Column(Numeric(12, 2), nullable=False)

    # Denormalized for fast reads / debugging; the AdvancePayout row
    # remains the authoritative record.
    advance_paid = Column(Numeric(12, 2), nullable=False, default=0)
    advance_paid_at = Column(DateTime(timezone=True), nullable=True)
    reconciled_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), default=_now)

    user = relationship("User", back_populates="sales")
    advance_payout = relationship("AdvancePayout", back_populates="sale", uselist=False)

    __table_args__ = (
        Index("ix_sales_user_status", "user_id", "status"),
    )


class AdvancePayout(Base):
    """
    One row per sale that has ever received an advance.
    UNIQUE(sale_id) is what actually guarantees "never advance the
    same sale twice, even if the job runs multiple times."
    """
    __tablename__ = "advance_payouts"

    id = Column(String, primary_key=True, default=_uuid)
    sale_id = Column(String, ForeignKey("sales.id"), nullable=False, unique=True)
    user_id = Column(String, ForeignKey("users.id"), nullable=False)
    amount = Column(Numeric(12, 2), nullable=False)
    created_at = Column(DateTime(timezone=True), default=_now)

    sale = relationship("Sale", back_populates="advance_payout")


class Withdrawal(Base):
    __tablename__ = "withdrawals"

    id = Column(String, primary_key=True, default=_uuid)
    user_id = Column(String, ForeignKey("users.id"), nullable=False)
    amount = Column(Numeric(12, 2), nullable=False)
    status = Column(SAEnum(WithdrawalStatus), nullable=False, default=WithdrawalStatus.INITIATED)
    created_at = Column(DateTime(timezone=True), default=_now)
    updated_at = Column(DateTime(timezone=True), default=_now, onupdate=_now)

    user = relationship("User", back_populates="withdrawals")


class LedgerEntry(Base):
    """
    Append-only audit trail. Every balance-affecting event writes
    exactly one row here. Balance can always be recomputed as
    SUM(ledger_entries.amount) for a user, which is used by the
    /users/{id}/ledger endpoint and by tests to cross-check the
    materialized `users.withdrawable_balance`.
    """
    __tablename__ = "ledger_entries"

    id = Column(String, primary_key=True, default=_uuid)
    user_id = Column(String, ForeignKey("users.id"), nullable=False)
    entry_type = Column(SAEnum(LedgerEntryType), nullable=False)
    amount = Column(Numeric(12, 2), nullable=False)  # signed
    sale_id = Column(String, ForeignKey("sales.id"), nullable=True)
    withdrawal_id = Column(String, ForeignKey("withdrawals.id"), nullable=True)
    note = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), default=_now)

    user = relationship("User", back_populates="ledger_entries")