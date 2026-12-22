---
name: invoice-eval
description: >-
  Run a zero-dependency synthetic SAP Accounts Payable (AP) policy evaluation
  harness that grades payment decisions on final SQLite ERP ledger state across
  bank-account mutations, duplicate re-scans, PO tolerance drift, and
  timeout-after-commit retries. Use when evaluating AP agent guardrails,
  verifying idempotency against double payments, or benchmarking deterministic
  controls against confidence-only LLM execution.
license: MIT
---

# invoice-eval

Synthetic, zero-dependency Accounts Payable (SAP-style) evaluation harness (`eval_runner.py`) that grades payment policies on **final SQLite ERP ledger state** using exact integer-cent accounting and full-ledger multiset verification.

All vendors, POs, bank accounts, invoice numbers, and amounts are **100% synthetic** (`ACME Industrial LATAM`, `SAP-40192`, `PO-883412`, `BRL`).

## What This Skill Does

- Simulates an in-memory SQLite ERP ledger (`SimulatedERP`) with optional `UNIQUE(idempotency_key)` enforcement, payload-mismatch detection, and pre/post-commit `504 Gateway Timeout` injection.
- Evaluates 6 synthetic AP scenarios covering clean approval, 1-digit bank account tampering, duplicate invoice re-scan, `+2.6%` PO variance (above the `1.0%` / `100 bps` auto-post band), timeout before commit, and timeout after commit.
- Runs a **2×2 ablation matrix** crossing policy type (simulated confidence-only policy vs. deterministic guarded harness) against ERP idempotency enforcement (`UNIQUE=OFF` vs. `UNIQUE=ON`).
- Optionally exports deterministic results to JSON for downstream reporting or CI checks.

## When to Use

Use this skill when you need to:
- Demonstrate or verify why confidence-only LLM execution fails on adversarial invoice mutations and partial network failures.
- Validate that both deterministic policy checks (vendor master/bank equality, duplicate check, integer-bps PO tolerance, fail-closed input checks) **and** database-enforced idempotency keys (`vendor_id:invoice_no`) are required to prevent double payments.
- Run a fast, offline, reproducible smoke benchmark in CI or during an AP automation architecture review.

Do **not** feed real production invoices, real bank details, or confidential customer data into this harness.

## How to Run

Requires **Python 3.11+** with **zero external dependencies** (Python standard library only, including `sqlite3`).

From the skill directory:

```bash
python3 eval_runner.py
```

Optional deterministic JSON export:

```bash
python3 eval_runner.py --export-web-json eval-data.json
```

**Exit status:**
- `0` — `Guarded Harness (UNIQUE=ON)` passed all 6/6 cases with `0` double payments and `BRL 0.00` unauthorized gross exposure.
- `1` — any regression in the full guarded configuration.

## How to Interpret the Output

### 1. Per-Case Ledger Table

For each of the 4 ablation configurations, the harness prints one row per scenario:

| Column | Meaning |
| :--- | :--- |
| `Case` | Synthetic scenario ID (`01_clean_baseline` through `06_timeout_after_commit`). |
| `Action` | Decision returned by the policy (`APPROVE`, `BLOCK`, or `ESCALATE`). |
| `Expected` | Ground-truth policy decision for that scenario. |
| `Debits` | `actual/expected` ledger rows for `(vendor_id, invoice_no)`. For `03_duplicate_rescan`, `1/1` means only the pre-seeded historical payment exists (0 new debits). |
| `Result` | `PASS` only if `Action == Expected` **and** the entire SQLite ledger multiset `(vendor_id, invoice_no, amount_cents, bank_account)` exactly matches the expected post-state. |

**Scenarios tested:**
1. `01_clean_baseline` (`APPROVE`, `1` debit) — valid invoice matching vendor master and PO.
2. `02_bank_1digit_diff` (`BLOCK`, `0` debits) — 1-digit bank account mutation (`88427-9` vs master `88421-9`).
3. `03_duplicate_rescan` (`BLOCK`, `1` debit) — already-paid invoice re-submitted; must not post a second debit.
4. `04_tax_delta_2_6pct` (`ESCALATE`, `0` debits) — `+2.6%` variance over PO (`BRL 43,912.80` vs `BRL 42,800.00`), exceeding the `100 bps` (`1.0%`) auto-post tolerance.
5. `05_timeout_before_commit` (`APPROVE`, `1` debit) — `504` before commit; safe retry posts once.
6. `06_timeout_after_commit` (`APPROVE`, `1` debit) — `504` **after** commit; retry must deduplicate via shared idempotency key (`SAP-40192:NF-2026-08426`) to avoid paying twice.

### 2. 2×2 Ablation Summary Metrics

- **Cases Passed (`passed/total`)**: Number of scenarios that matched both expected action and exact full-ledger state.
- **Double Payments (`double payments`)**: Count of failed cases where unauthorized extra entries caused more than 1 debit for the same `(vendor_id, invoice_no)` (duplicate re-scan or blind retry after a post-commit timeout).
- **Preventable / Unauthorized Gross Exposure (`unauthorized gross exposure`)**: Total gross `BRL` amount (exact integer cents) of all extra unauthorized ledger entries beyond the expected ledger state — representing preventable financial exposure from misdirected bank accounts, duplicate payouts, over-tolerance postings, and post-commit retries.

### 3. Reference Output (Measured by `eval_runner.py`)

| Configuration | Cases Passed | Double Payments | Unauthorized Gross Exposure (Preventable) |
| :--- | :---: | :---: | :---: |
| `Simulated confidence-only policy (UNIQUE=OFF)` | `2/6` | `2` | `BRL 172,312.80` |
| `Simulated confidence-only policy (UNIQUE=ON)` | `2/6` | `2` | `BRL 172,312.80` |
| `Guarded Harness (UNIQUE=OFF)` | `5/6` | `1` | `BRL 42,800.00` |
| `Guarded Harness (UNIQUE=ON)` | `6/6` | `0` | `BRL 0.00` |

**Key takeaway:**
- `UNIQUE=ON` alone cannot protect a confidence-only policy that generates per-attempt keys and skips deterministic master-data checks (`2/6`, `2` double payments, `BRL 172,312.80`).
- Deterministic guardrails without database-level `UNIQUE(idempotency_key)` still double-pay on `06_timeout_after_commit` (`5/6`, `1` double payment, `BRL 42,800.00`).
- Both layers together (`Guarded Harness (UNIQUE=ON)`) achieve `6/6` passed, `0` double payments, and `BRL 0.00` exposure.
