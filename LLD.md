# Low-Level Design — User Payout Management System

## 1. Problem Recap

- Every sale starts `pending`.
- All pending sales are eligible for an **advance payout of 10% of earnings**,
  paid at most once per sale, even if the advance job is re-run.
- An admin later **reconciles** each sale to `approved` or `rejected`:
  - `approved` → pay the user `earning - advance_paid`.
  - `rejected` → claw back the advance: adjustment is `-advance_paid`.
- Users can withdraw **at most once every 24 hours**.
- If a withdrawal later fails/is cancelled/rejected, the amount must be
  **credited back** and the user allowed to withdraw again immediately.

## 2. Entities & Relationships

```
User (1) ──< Sale (N)
User (1) ──< AdvancePayout (N)      [1:1 with Sale via unique sale_id]
User (1) ──< Withdrawal (N)
User (1) ──< LedgerEntry (N)
Sale (1) ──< AdvancePayout (0..1)
Sale (1) ──< LedgerEntry (N)         [advance + settlement entries]
Withdrawal (1) ──< LedgerEntry (N)   [debit + optional reversal]
```

### Why a ledger table?

A naive design stores only `User.withdrawable_balance` and mutates it in
place (`balance += x`). That makes it very easy to double-credit an advance
payout on a re-run, or to lose track of why a balance changed. Instead:

- **`ledger_entries`** is an **append-only, signed** log — the single
  source of truth for every balance-affecting event
  (`advance_payout`, `final_settlement`, `withdrawal_debit`,
  `withdrawal_reversal`).
- **`users.withdrawable_balance`** is a materialized cache of
  `SUM(ledger_entries.amount)`, updated atomically in the same DB
  transaction as the ledger write, so reads stay O(1).
- The cache can always be **replayed/audited** against the ledger
  (see `LedgerService.balance_from_ledger`, used directly in tests).

This is the same pattern real payment systems (Stripe Connect, Razorpay
ledgers) use, and it makes Question 2 ("failed payout recovery") trivial:
a reversal is just another signed ledger row, not a special case.

## 3. Schema

```sql
users(
  id              TEXT PRIMARY KEY,
  name            TEXT NOT NULL,
  withdrawable_balance NUMERIC(12,2) NOT NULL DEFAULT 0,
  last_withdrawal_at   TIMESTAMPTZ,
  created_at      TIMESTAMPTZ NOT NULL
)

sales(
  id              TEXT PRIMARY KEY,
  user_id         TEXT NOT NULL REFERENCES users(id),
  brand           TEXT NOT NULL,
  status          TEXT NOT NULL CHECK (status IN ('pending','approved','rejected')),
  earning         NUMERIC(12,2) NOT NULL,
  advance_paid    NUMERIC(12,2) NOT NULL DEFAULT 0,
  advance_paid_at TIMESTAMPTZ,
  reconciled_at   TIMESTAMPTZ,
  created_at      TIMESTAMPTZ NOT NULL
)
INDEX ix_sales_user_status (user_id, status)

advance_payouts(
  id         TEXT PRIMARY KEY,
  sale_id    TEXT NOT NULL UNIQUE REFERENCES sales(id),   -- <-- idempotency guarantee
  user_id    TEXT NOT NULL REFERENCES users(id),
  amount     NUMERIC(12,2) NOT NULL,
  created_at TIMESTAMPTZ NOT NULL
)

withdrawals(
  id         TEXT PRIMARY KEY,
  user_id    TEXT NOT NULL REFERENCES users(id),
  amount     NUMERIC(12,2) NOT NULL,
  status     TEXT NOT NULL CHECK (status IN
             ('initiated','completed','failed','cancelled','rejected')),
  created_at TIMESTAMPTZ NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL
)

ledger_entries(
  id             TEXT PRIMARY KEY,
  user_id        TEXT NOT NULL REFERENCES users(id),
  entry_type     TEXT NOT NULL CHECK (entry_type IN
                 ('advance_payout','final_settlement','withdrawal_debit','withdrawal_reversal')),
  amount         NUMERIC(12,2) NOT NULL,     -- signed
  sale_id        TEXT REFERENCES sales(id),
  withdrawal_id  TEXT REFERENCES withdrawals(id),
  note           TEXT,
  created_at     TIMESTAMPTZ NOT NULL
)
```

**Money type:** `NUMERIC(12,2)`, handled as Python `Decimal` everywhere
(never `float`), to avoid rounding drift across thousands of 10%
calculations.

## 4. Class Design (service layer)

```
LedgerService
  + post(user, entry_type, amount, sale_id?, withdrawal_id?, note?) -> LedgerEntry
  + balance_from_ledger(user_id) -> Decimal        # audit / test cross-check

SaleService
  + get_or_create_user(user_id, name?) -> User
  + create_sale(user_id, brand, earning) -> Sale
  + get_sale(sale_id) -> Sale
  + get_user(user_id) -> User

AdvancePayoutService
  + run(user_id?) -> list[AdvancePayout]           # the batch job
  - _eligible_pending_sales(user_id?) -> list[Sale]
  - _advance_single_sale(sale) -> AdvancePayout | None

ReconciliationService
  + reconcile(sale_id, new_status) -> Sale
  + reconcile_bulk(updates) -> list[Sale]

WithdrawalService
  + initiate(user_id, amount) -> Withdrawal
  + update_status(withdrawal_id, new_status) -> Withdrawal
  - _latest_blocking_withdrawal(user_id) -> Withdrawal | None
```

Each service takes a `Session` in its constructor and does one job
(single-responsibility). `main.py` only wires HTTP → service calls
and commits the transaction; all business rules live in the service
layer so they're reusable from a CLI, a cron job, or tests without
FastAPI in the loop.

## 5. Key Design Decisions & Trade-offs

### 5.1 Advance-payout idempotency: unique constraint, not a boolean flag
A `sales.advance_already_paid BOOLEAN` flag is the obvious first
instinct, but it's racy: two concurrent job runs can both read
`False`, both proceed, both flip it to `True`. Instead, `AdvancePayout`
is its own table with **`sale_id UNIQUE`**. The insert either succeeds
(this run gets to pay the advance) or fails with an `IntegrityError`
(another run already did) — the database itself is the lock. Trade-off:
one extra table and an extra row per advance, in exchange for
correctness under concurrency without needing `SELECT ... FOR UPDATE`
or a distributed lock.

### 5.2 Reconciliation is a one-way transition, not upsert-style
`reconcile()` raises `AlreadyReconciled` if the sale isn't currently
`pending`. This is a deliberate choice over silently no-op'ing or
silently re-settling: a second reconciliation call for the same sale
almost certainly indicates a bug or a duplicate admin action upstream,
and it's cheaper to surface that loudly than to have the ledger quietly
drift. If the business genuinely needs "undo a reconciliation," that
should be a distinct, explicit operation that posts its own reversing
ledger entry — not implicit behavior of calling `reconcile` twice.

### 5.3 Withdrawal cooldown keys off *withdrawal history*, not a single timestamp
Rather than a single `last_withdrawal_at` column, the cooldown check
looks at the most recent withdrawal that is `initiated` or `completed`.
A withdrawal that ends in `failed`/`cancelled`/`rejected` is excluded
from that lookup entirely — from the user's perspective, "the money never
actually left," so it shouldn't cost them their daily withdrawal window.
This directly implements Question 2's "allow the user to initiate another
withdrawal for that amount" without needing a separate flag or manual
timestamp reset.

### 5.4 Funds are reserved at withdrawal *initiation*, not at completion
`initiate()` immediately debits the ledger (`withdrawal_debit`), before
the money has actually left the system. This prevents a user from
initiating two withdrawals against the same balance before the first
one clears (the cooldown rule also prevents this, but the debit is a
second, independent safety net e.g. for admin-initiated withdrawals that
might bypass the cooldown check). If the withdrawal later fails, the
reversal entry gives the money back; if it completes, no further ledger
entry is needed since the debit already accounted for it.

### 5.5 Balances are allowed to go negative
If a user already withdrew an advance and the sale is later rejected,
the clawback can push `withdrawable_balance` negative — this is modeled
as a receivable the platform is owed, not silently clamped to zero
(which would let users keep money they weren't entitled to). Future
approvals/advances net against this debt automatically since every
change goes through the same signed ledger.

## 6. API Design

| Method | Path | Purpose |
|---|---|---|
| POST | `/sales` | Create a pending sale |
| GET | `/sales/{sale_id}` | Fetch a sale |
| POST | `/advance-payouts/run?user_id=` | Run the advance-payout batch job (idempotent, optionally scoped to one user) |
| POST | `/sales/{sale_id}/reconcile` | Reconcile a single sale (`{"status": "approved"｜"rejected"}`) |
| POST | `/reconcile/bulk` | Reconcile many sales in one call (matches the admin-table workflow in the PDF) |
| GET | `/users/{user_id}/balance` | Current withdrawable balance |
| GET | `/users/{user_id}/ledger` | Full signed audit trail |
| POST | `/withdrawals` | Initiate a withdrawal (`{"user_id","amount"}`) — enforces cooldown + balance check |
| POST | `/withdrawals/{id}/status` | Update terminal status (`completed`/`failed`/`cancelled`/`rejected`) — triggers reversal on failure |

All domain errors (`AlreadyReconciled`, `InsufficientBalance`,
`WithdrawalCooldownActive`, etc.) are mapped to appropriate HTTP status
codes (400/404/429) via a single FastAPI exception handler, so services
never import FastAPI or know about HTTP at all.

## 7. Edge Cases Handled

| Case | Behavior |
|---|---|
| Advance-payout job runs twice / concurrently | Second attempt per sale is a silent no-op (unique constraint) |
| Reconcile an already-reconciled sale | `409`-style `AlreadyReconciled` error, ledger untouched |
| Reconcile to an invalid status (e.g. back to `pending`) | `InvalidReconciliationStatus` error |
| Withdraw more than available balance | `InsufficientBalance` error |
| Withdraw twice within 24h | `WithdrawalCooldownActive` (429) with `retry_after_seconds` |
| Withdrawal fails/cancelled/rejected | Amount reversed to balance; does **not** count against the 24h cooldown |
| Withdrawal marked `completed` then a second withdrawal attempted same day | Still blocked by cooldown (completed withdrawals *do* count) |
| Sale rejected after its advance was already withdrawn | Balance goes negative (modeled as a receivable) instead of being clamped |
| Non-existent sale/user/withdrawal referenced | `404`-style `NotFound` errors |
| Double-transition on a withdrawal (e.g. `completed` → `failed`) | Rejected — a withdrawal can only leave `initiated` once |

## 8. What I'd add for production

- Postgres with `SELECT ... FOR UPDATE` (or serializable transactions)
  on the `users` row during withdrawal initiation, for stronger
  guarantees under very high concurrency than SQLite's default locking.
- Authn/authz (this assignment intentionally has none, per the brief's
  focus on LLD).
- A real outbox/webhook mechanism to receive `completed`/`failed`
  callbacks from a payment gateway instead of admin-driven status
  updates.
- Pagination on `/users/{id}/ledger`.
