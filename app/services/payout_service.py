from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime, timezone

from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from app.models import Sale, SaleStatus, AdvancePayout, LedgerEntryType
from app.services.ledger_service import LedgerService
from app.services.sale_service import SaleService
from app.exceptions import SaleNotFound, AlreadyReconciled, InvalidReconciliationStatus

ADVANCE_RATE = Decimal("0.10")


def _round_money(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class AdvancePayoutService:
    """
    Handles the advance-payout batch job (Business Rule 1).

    Idempotency strategy (belt AND suspenders):
      1. Application-level filter: only sales with status=PENDING and
         no existing AdvancePayout row are considered.
      2. Database-level guarantee: AdvancePayout.sale_id is UNIQUE.
         If two workers race on the same sale, the loser's INSERT
         fails with IntegrityError and is simply skipped - the sale
         was already advanced by the winner. This means the job is
         safe to run concurrently or replay after a crash without a
         distributed lock.
    """

    def __init__(self, db: Session):
        self.db = db
        self.ledger = LedgerService(db)
        self.sales = SaleService(db)

    def _eligible_pending_sales(self, user_id: str | None = None):
        q = self.db.query(Sale).filter(
            Sale.status == SaleStatus.PENDING,
            Sale.advance_payout == None,  # noqa: E711
        )
        if user_id:
            q = q.filter(Sale.user_id == user_id)
        return q.all()

    def run(self, user_id: str | None = None) -> list[AdvancePayout]:
        created: list[AdvancePayout] = []
        for sale in self._eligible_pending_sales(user_id):
            result = self._advance_single_sale(sale)
            if result is not None:
                created.append(result)
        return created

    def _advance_single_sale(self, sale: Sale) -> AdvancePayout | None:
        amount = _round_money(sale.earning * ADVANCE_RATE)
        user = self.sales.get_user(sale.user_id)

        advance = AdvancePayout(sale_id=sale.id, user_id=user.id, amount=amount)
        self.db.add(advance)
        try:
            # Flush now so the UNIQUE(sale_id) constraint is checked
            # immediately - this is what makes concurrent/duplicate
            # job runs safe.
            self.db.flush()
        except IntegrityError:
            self.db.rollback()
            return None  # another run already advanced this sale

        sale.advance_paid = amount
        sale.advance_paid_at = datetime.now(timezone.utc)
        self.db.add(sale)

        self.ledger.post(
            user, LedgerEntryType.ADVANCE_PAYOUT, amount,
            sale_id=sale.id, note=f"10% advance on sale {sale.id}",
        )
        self.db.flush()
        return advance


class ReconciliationService:
    """
    Handles Business Rule 2: turning a PENDING sale into
    APPROVED/REJECTED and settling the difference against any
    advance already paid.
    """

    def __init__(self, db: Session):
        self.db = db
        self.ledger = LedgerService(db)
        self.sales = SaleService(db)

    def reconcile(self, sale_id: str, new_status: SaleStatus) -> Sale:
        sale = self.sales.get_sale(sale_id)

        if new_status not in (SaleStatus.APPROVED, SaleStatus.REJECTED):
            raise InvalidReconciliationStatus(
                "Reconciliation target status must be 'approved' or 'rejected'"
            )
        if sale.status != SaleStatus.PENDING:
            # Idempotent-safe: re-reconciling is rejected rather than
            # silently double-settling the ledger.
            raise AlreadyReconciled(
                f"Sale {sale_id} is already {sale.status.value}, cannot reconcile again"
            )

        user = self.sales.get_user(sale.user_id)
        advance = sale.advance_paid or Decimal("0")

        if new_status == SaleStatus.APPROVED:
            settlement = sale.earning - advance
            note = f"approved settlement (earning {sale.earning} - advance {advance})"
        else:  # REJECTED
            settlement = -advance
            note = f"rejected adjustment (claw back advance {advance})"

        self.ledger.post(
            user, LedgerEntryType.FINAL_SETTLEMENT, settlement,
            sale_id=sale.id, note=note,
        )

        sale.status = new_status
        sale.reconciled_at = datetime.now(timezone.utc)
        self.db.add(sale)
        self.db.flush()
        return sale

    def reconcile_bulk(self, updates: list[dict]) -> list[Sale]:
        """updates: [{"sale_id": ..., "status": "approved"|"rejected"}, ...]"""
        results = []
        for u in updates:
            results.append(self.reconcile(u["sale_id"], SaleStatus(u["status"])))
        return results