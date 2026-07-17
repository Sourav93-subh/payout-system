<div align="center">

# 💸 User Payout Management System

**A Low-Level Design + production-style implementation for an affiliate-sales payout engine.**

10% advance payouts · admin reconciliation · signed ledger · 24h withdrawal cooldown · failed-payout recovery

[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![SQLAlchemy](https://img.shields.io/badge/SQLAlchemy-2.0-D71F00?logo=sqlite&logoColor=white)](https://www.sqlalchemy.org/)
[![Tests](https://img.shields.io/badge/tests-10%20passing-2ea44f?logo=pytest&logoColor=white)](./tests)
[![License](https://img.shields.io/badge/license-MIT-blue.svg)](#)

[Design Doc](./LLD.md) · [Quick Start](#-quick-start) · [API Reference](#-api-reference) · [Tests](#-tests)

</div>

---

## 📖 Overview

Every affiliate sale enters the system as `pending`. Users get an **instant 10% advance** on all pending sales so they're not waiting on the full reconciliation cycle. Later, an admin reconciles each sale to `approved` or `rejected`, and the system settles the difference — clawing back the advance on rejections, paying the remainder on approvals. Withdrawals are capped at once per 24 hours, but a failed/cancelled payout is credited straight back so the user never loses their turn.

> 📄 The **[full Low-Level Design](./LLD.md)** covers the schema, class design, API design, every edge case, and the reasoning behind each trade-off. Start there if you want the "why," not just the "what."

## ✨ Highlights

| | |
|---|---|
| 🔒 **Idempotent by construction** | Advance payouts are guarded by a DB-level `UNIQUE(sale_id)` constraint — safe to re-run or race, never double-pays |
| 📒 **Ledger-first architecture** | Every balance change is a signed, append-only row; the cached balance can always be replayed and audited against it |
| ⏱️ **Smart cooldown** | The 24h withdrawal limit only counts withdrawals that actually happened — a failed one doesn't cost you your window |
| 🧮 **Decimal-safe money** | All amounts use Python `Decimal` + `NUMERIC(12,2)`, never `float` — no rounding drift across thousands of 10% calculations |
| ✅ **Fully tested** | 10 tests reproduce the assignment's exact worked example plus every edge case in the LLD |

## 🏗️ Architecture

```mermaid
flowchart LR
    A[Sale created<br/>status: pending] -->|advance job| B[10% Advance Payout]
    B -->|admin reconciles| C{Reconciliation}
    C -->|approved| D[Settle: earning − advance]
    C -->|rejected| E[Clawback: −advance]
    D --> F[(Ledger)]
    E --> F
    B --> F
    F --> G[User Balance]
    G -->|initiate| H[Withdrawal]
    H -->|completed| I[Done]
    H -->|failed / cancelled / rejected| J[Reversed back to balance]
    J -.->|retry allowed immediately| H
```

Every arrow into `Ledger` is a signed entry — `advance_payout`, `final_settlement`, `withdrawal_debit`, or `withdrawal_reversal`. The user's balance is never mutated directly; it's a cache of `SUM(ledger_entries.amount)`.

## 🧰 Stack

`Python 3.11+` · `FastAPI` · `SQLAlchemy 2.0` · `SQLite` (swap to Postgres via `DATABASE_URL`) · `pytest`

## 🚀 Quick Start

```bash
python3 -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt

uvicorn app.main:app --reload
```

Open **http://127.0.0.1:8000/docs** for the interactive Swagger UI.

## 🧪 Tests

```bash
pytest tests/ -v
```

<details>
<summary><b>10 passing tests — click to expand what's covered</b></summary>

- ✅ Exact worked example from the assignment PDF (3×₹40 sales → ₹12 advance → ₹80 final)
- ✅ Advance-payout job is idempotent, even if re-run or triggered concurrently
- ✅ Approved-sale settlement formula (`earning − advance`)
- ✅ Rejected-sale settlement formula (`−advance`)
- ✅ A sale can't be reconciled twice
- ✅ 24h withdrawal cooldown blocks a second withdrawal
- ✅ Failed withdrawal is credited back **and** doesn't block an immediate retry
- ✅ A *completed* withdrawal still counts against the cooldown
- ✅ Balance can legitimately go negative (advance withdrawn, then sale rejected)
- ✅ Withdrawal blocked when balance is insufficient

</details>

## 📡 API Reference

| Method | Endpoint | Description |
|---|---|---|
| `POST` | `/sales` | Create a pending sale |
| `GET` | `/sales/{sale_id}` | Fetch a sale |
| `POST` | `/advance-payouts/run?user_id=` | Run the advance-payout batch job |
| `POST` | `/sales/{sale_id}/reconcile` | Reconcile one sale → `approved` or `rejected` |
| `POST` | `/reconcile/bulk` | Reconcile many sales in one call |
| `GET` | `/users/{user_id}/balance` | Current withdrawable balance |
| `GET` | `/users/{user_id}/ledger` | Full signed audit trail |
| `POST` | `/withdrawals` | Initiate a withdrawal |
| `POST` | `/withdrawals/{id}/status` | Update status → triggers reversal on failure |

<details>
<summary><b>Full walkthrough (click to expand)</b></summary>

```bash
# 1. Create 3 pending sales for john_doe (₹40 each), matching the PDF example
curl -X POST localhost:8000/sales -H 'Content-Type: application/json' \
  -d '{"user_id":"john_doe","brand":"brand_1","earning":40}'
# ...repeat 3x, capture the returned sale ids

# 2. Run the advance-payout job → pays 10% (₹12 total) on all 3
curl -X POST "localhost:8000/advance-payouts/run?user_id=john_doe"

# 3. Check balance
curl localhost:8000/users/john_doe/balance
# => {"withdrawable_balance": "12.00", ...}

# 4. Reconcile: sale 1 rejected, sales 2 & 3 approved
curl -X POST localhost:8000/sales/{sale1_id}/reconcile -d '{"status":"rejected"}' -H 'Content-Type: application/json'
curl -X POST localhost:8000/sales/{sale2_id}/reconcile -d '{"status":"approved"}' -H 'Content-Type: application/json'
curl -X POST localhost:8000/sales/{sale3_id}/reconcile -d '{"status":"approved"}' -H 'Content-Type: application/json'

# 5. Balance is now 80 (= 40 + 40 earned, 0 net from the rejected sale)
curl localhost:8000/users/john_doe/balance

# 6. Withdraw, then simulate a bank failure, then see it credited back
curl -X POST localhost:8000/withdrawals -d '{"user_id":"john_doe","amount":50}' -H 'Content-Type: application/json'
curl -X POST localhost:8000/withdrawals/{withdrawal_id}/status -d '{"status":"failed"}' -H 'Content-Type: application/json'
curl localhost:8000/users/john_doe/balance   # back to 80, and a retry is allowed immediately

# 7. Full signed audit trail
curl localhost:8000/users/john_doe/ledger
```

</details>

## 📂 Project Layout

```
payout-system/
├── LLD.md                        📄 Full design document — start here
├── README.md
├── requirements.txt
├── app/
│   ├── main.py                    FastAPI routes (thin — wiring + commit only)
│   ├── models.py                   SQLAlchemy models
│   ├── schemas.py                   Pydantic request/response models
│   ├── exceptions.py                 Domain errors → HTTP status mapping
│   ├── database.py                    Engine/session setup
│   └── services/
│       ├── ledger_service.py           Single source of truth for balances
│       ├── sale_service.py              Sale/user CRUD
│       ├── payout_service.py             Advance-payout job + reconciliation
│       └── withdrawal_service.py          24h cooldown + failed-payout recovery
└── tests/
    └── test_payout_flow.py        10 tests, including the PDF's worked example
```

## 💡 Design Decisions (short version)

- **Ledger over mutable balance** — every credit/debit is an immutable, signed row; the balance is a derived cache, not the source of truth. *(Full reasoning: [LLD.md §5](./LLD.md#5-key-design-decisions--trade-offs))*
- **DB constraint over application flag** — advance-payout idempotency is enforced by SQLite/Postgres itself (`UNIQUE(sale_id)`), so it holds even under concurrent job runs.
- **Cooldown keys off withdrawal history, not a timestamp column** — a failed withdrawal is simply excluded from the lookup, which is what makes "failed payout recovery" fall out naturally instead of needing special-case code.
- **Negative balances are allowed, not clamped** — a clawback on an already-withdrawn advance is a real receivable, not something to hide.

---

<div align="center">

Built as part of an SDE Intern take-home assignment. See **[LLD.md](./LLD.md)** for the complete design write-up.

</div>