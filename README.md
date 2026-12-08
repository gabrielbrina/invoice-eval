# invoice-eval

**Would your AI agent pay the same invoice twice?**

A minimal, zero-dependency synthetic evaluation harness for enterprise Accounts Payable (SAP-style) AI agents. Inspired by database-state evaluation patterns (such as Sierra's τ-bench), it grades agents on **final ERP ledger state** rather than prompt-level vibes.

## Why This Exists

In production enterprise automation, clean test invoices only prove the happy path. Real financial risk lives in subtle mutations and partial failures:
- **1-digit bank account mutation** (`88427-9` vs vendor master `88421-9`)
- **Duplicate re-scan** (same invoice submitted under a new PDF filename)
- **Tax / PO tolerance drift** (`+2.6%` above the `1.0%` auto-post band)
- **Timeout after commit (`504 Gateway Timeout`)** — the ERP commits the debit, then drops the HTTP response before returning `200 OK`. A naive agent retries blindly and **pays the invoice twice**.

## Reproduce in 1 Command

Requires Python 3.11+ (zero external dependencies; uses stdlib `sqlite3`):

```bash
python3 eval_runner.py
```

### Measured Output (Synthetic 6-Case Suite)

| System | Cases Passed | Double Payments | Preventable Exposure |
| :--- | :---: | :---: | :---: |
| **Naive LLM Agent** (confidence ≥ 0.90, blind retry) | `2 / 6` | `2` | `$172,312.80` |
| **Guarded Harness** (deterministic checks + idempotency key) | `6 / 6` | `0` | `$0.00` |

## Interactive Browser Lab

Open [`web/index.html`](web/index.html) locally (or try it live at [gabrielbrina.com.br/eval/](https://gabrielbrina.com.br/eval/)) to inject mutations, predict `APPROVE / ESCALATE / BLOCK`, inspect the guardrail trace, and adjust the confidence threshold trade-off.

## Core Design Rules Demonstrated
1. **Never delegate master-data equality to an LLM** — bank account validation and duplicate checks are deterministic hard-blocks.
2. **Every write path requires a deterministic idempotency key** shared across retries (`vendor_id:invoice_no`), plus a ledger read-before-retry check after timeouts.
3. **Fail closed on ambiguity** — out-of-tolerance deltas escalate to a human exception queue with a structured diff.

*(All invoice data, vendor IDs, and amounts in this repository are 100% synthetic.)*
