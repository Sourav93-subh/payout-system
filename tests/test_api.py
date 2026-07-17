from decimal import Decimal
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import SaleStatus, WithdrawalStatus
from app.services.sale_service import SaleService
from app.services.payout_service import AdvancePayoutService, ReconciliationService
from app.services.withdrawal_service import WithdrawalService
from app.services.ledger_service import LedgerService
from app.exceptions import (
    AlreadyReconciled, WithdrawalCooldownActive, InsufficientBalance,
)


@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    yield session
    session.close()


def test_assignment_worked_example(db):
    """
    Reproduces the exact example from the assignment PDF:
    3 pending sales of ₹40 each -> ₹12 total advance (10%) ->
    reconcile as rejected/approved/approved -> final payout ₹68.
    """
    sales = SaleService(db)
    advance_svc = AdvancePayoutService(db)
    recon_svc = ReconciliationService(db)

    s1 = sales.create_sale("john_doe", "brand_1", Decimal("40"))
    s2 = sales.create_sale("john_doe", "brand_1", Decimal("40"))
    s3 = sales.create_sale("john_doe", "brand_1", Decimal("40"))
    db.commit()

    created = advance_svc.run(user_id="john_doe")
    db.commit()
    assert len(created) == 3
    assert sum(a.amount for a in created) == Decimal("12.00")

    user = sales.get_user("john_doe")
    assert user.withdrawable_balance == Decimal("12.00")

    recon_svc.reconcile(s1.id, SaleStatus.REJECTED)
    recon_svc.reconcile(s2.id, SaleStatus.APPROVED)
    recon_svc.reconcile(s3.id, SaleStatus.APPROVED)
    db.commit()

    # The PDF's "Final Payout = ₹68" is the *incremental* settlement
    # posted during reconciliation (-4 + 36 + 36), on top of the ₹12
    # already advanced. The user's cumulative balance is therefore
    # 12 + 68 = 80, which also equals the sum of the two approved
    # sales' full earnings (40 + 40) since the rejected sale nets to
    # zero once its advance is clawed back.
    user = sales.get_user("john_doe")
    assert user.withdrawable_balance == Decimal("80.00")

    # Ledger must independently reproduce the same total.
    assert LedgerService(db).balance_from_ledger("john_doe") == Decimal("80.00")


def test_advance_payout_never_paid_twice_even_if_job_reruns(db):
    sales = SaleService(db)
    advance_svc = AdvancePayoutService(db)

    sale = sales.create_sale("u1", "brand_1", Decimal("30"))
    db.commit()

    first_run = advance_svc.run()
    db.commit()
    second_run = advance_svc.run()  # simulate job firing again
    db.commit()

    assert len(first_run) == 1
    assert len(second_run) == 0  # nothing new advanced

    user = sales.get_user("u1")
    assert user.withdrawable_balance == Decimal("3.00")  # not 6.00


def test_reconcile_approved_case_from_pdf(db):
    sales = SaleService(db)
    advance_svc = AdvancePayoutService(db)
    recon_svc = ReconciliationService(db)

    sale = sales.create_sale("u2", "brand_1", Decimal("30"))
    db.commit()
    advance_svc.run()
    db.commit()

    recon_svc.reconcile(sale.id, SaleStatus.APPROVED)
    db.commit()

    # advance (3) + settlement (27) = full earning (30)
    user = sales.get_user("u2")
    assert user.withdrawable_balance == Decimal("30.00")


def test_reconcile_rejected_case_from_pdf(db):
    sales = SaleService(db)
    advance_svc = AdvancePayoutService(db)
    recon_svc = ReconciliationService(db)

    sale = sales.create_sale("u3", "brand_1", Decimal("50"))
    db.commit()
    advance_svc.run()
    db.commit()

    recon_svc.reconcile(sale.id, SaleStatus.REJECTED)
    db.commit()

    # advance (5) - clawback (5) = 0: user nets nothing from a rejected sale.
    user = sales.get_user("u3")
    assert user.withdrawable_balance == Decimal("0.00")


def test_cannot_reconcile_same_sale_twice(db):
    sales = SaleService(db)
    recon_svc = ReconciliationService(db)

    sale = sales.create_sale("u4", "brand_1", Decimal("20"))
    db.commit()
    recon_svc.reconcile(sale.id, SaleStatus.APPROVED)
    db.commit()

    with pytest.raises(AlreadyReconciled):
        recon_svc.reconcile(sale.id, SaleStatus.REJECTED)


def test_withdrawal_cooldown_blocks_second_withdrawal_same_day(db):
    sales = SaleService(db)
    advance_svc = AdvancePayoutService(db)
    recon_svc = ReconciliationService(db)
    wd_svc = WithdrawalService(db)

    sale = sales.create_sale("u5", "brand_1", Decimal("100"))
    db.commit()
    advance_svc.run()
    db.commit()
    recon_svc.reconcile(sale.id, SaleStatus.APPROVED)
    db.commit()

    wd_svc.initiate("u5", Decimal("50"))
    db.commit()

    with pytest.raises(WithdrawalCooldownActive):
        wd_svc.initiate("u5", Decimal("10"))


def test_failed_withdrawal_is_credited_back_and_does_not_block_retry(db):
    sales = SaleService(db)
    advance_svc = AdvancePayoutService(db)
    recon_svc = ReconciliationService(db)
    wd_svc = WithdrawalService(db)

    sale = sales.create_sale("u6", "brand_1", Decimal("100"))
    db.commit()
    advance_svc.run()
    db.commit()
    recon_svc.reconcile(sale.id, SaleStatus.APPROVED)
    db.commit()

    user = sales.get_user("u6")
    balance_before = user.withdrawable_balance

    withdrawal = wd_svc.initiate("u6", Decimal("50"))
    db.commit()

    user = sales.get_user("u6")
    assert user.withdrawable_balance == balance_before - Decimal("50")

    # Payout fails downstream (bank rejects it, etc.)
    wd_svc.update_status(withdrawal.id, WithdrawalStatus.FAILED)
    db.commit()

    user = sales.get_user("u6")
    assert user.withdrawable_balance == balance_before  # credited back in full

    # Because the failed withdrawal doesn't count against the
    # cooldown, the user can immediately retry.
    retry = wd_svc.initiate("u6", Decimal("50"))
    db.commit()
    assert retry.status == WithdrawalStatus.INITIATED


def test_balance_can_go_negative_after_rejection_of_withdrawn_advance(db):
    """
    If the user already withdrew their advance and the sale is later
    rejected, the clawback can legitimately push withdrawable_balance
    negative. The system allows this (it's a receivable owed by the
    user) rather than silently dropping the adjustment - future
    payouts net against it before anything new can be withdrawn.
    """
    sales = SaleService(db)
    advance_svc = AdvancePayoutService(db)
    recon_svc = ReconciliationService(db)
    wd_svc = WithdrawalService(db)

    sale = sales.create_sale("u9", "brand_1", Decimal("50"))
    db.commit()
    advance_svc.run()  # advance = 5
    db.commit()

    first = wd_svc.initiate("u9", Decimal("5"))  # user withdraws the full advance
    db.commit()

    user = sales.get_user("u9")
    assert user.withdrawable_balance == Decimal("0.00")

    recon_svc.reconcile(sale.id, SaleStatus.REJECTED)  # clawback -5
    db.commit()

    user = sales.get_user("u9")
    assert user.withdrawable_balance == Decimal("-5.00")

    # Force the timestamp back so this check exercises the balance
    # rule specifically, independent of the 24h cooldown rule.
    first.created_at = datetime.now(timezone.utc) - timedelta(hours=25)
    db.add(first)
    db.commit()

    with pytest.raises(InsufficientBalance):
        wd_svc.initiate("u9", Decimal("1"))


def test_withdrawal_rejected_for_insufficient_balance(db):
    sales = SaleService(db)
    wd_svc = WithdrawalService(db)
    sales.get_or_create_user("u7")
    db.commit()

    with pytest.raises(InsufficientBalance):
        wd_svc.initiate("u7", Decimal("10"))


def test_completed_withdrawal_still_blocks_cooldown_but_does_not_get_reversed(db):
    sales = SaleService(db)
    advance_svc = AdvancePayoutService(db)
    recon_svc = ReconciliationService(db)
    wd_svc = WithdrawalService(db)

    sale = sales.create_sale("u8", "brand_1", Decimal("100"))
    db.commit()
    advance_svc.run()
    db.commit()
    recon_svc.reconcile(sale.id, SaleStatus.APPROVED)
    db.commit()

    withdrawal = wd_svc.initiate("u8", Decimal("20"))
    db.commit()
    wd_svc.update_status(withdrawal.id, WithdrawalStatus.COMPLETED)
    db.commit()

    user = sales.get_user("u8")
    balance_after_completion = user.withdrawable_balance

    with pytest.raises(WithdrawalCooldownActive):
        wd_svc.initiate("u8", Decimal("5"))

    # balance untouched by the blocked attempt
    user = sales.get_user("u8")
    assert user.withdrawable_balance == balance_after_completion