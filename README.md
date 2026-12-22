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
python3 -m unittest test_eval.py
```

### Measured Output (Synthetic 6-Case Suite — 2×2 Ablation)

| Configuration | Cases Passed | Double Payments | Unauthorized Gross Exposure |
| :--- | :---: | :---: | :---: |
| **Simulated confidence-only policy (`UNIQUE=OFF`)** | `2 / 6` | `2` | `BRL 172,312.80` |
| **Simulated confidence-only policy (`UNIQUE=ON`)** | `2 / 6` | `2` | `BRL 172,312.80` |
| **Guarded Harness (`UNIQUE=OFF`)** | `5 / 6` | `1` | `BRL 42,800.00` |
| **Guarded Harness (`UNIQUE=ON`)** | `6 / 6` | `0` | `BRL 0.00` |

## Agent Skill

This repository also ships an agent skill definition in [`SKILL.md`](SKILL.md) (stdlib-only, zero external dependencies).

## Interactive Browser Lab

Open [`web/index.html`](web/index.html) locally (or try it live at [gabrielbrina.com.br/eval/](https://gabrielbrina.com.br/eval/)) to inject mutations, predict `APPROVE / ESCALATE / BLOCK`, inspect the guardrail trace, and adjust the confidence threshold trade-off.

## Core Design Rules Demonstrated
1. **Never delegate master-data equality to an LLM** — bank account validation, vendor/company code verification, and duplicate checks are deterministic hard-blocks.
2. **Every write path requires a deterministic idempotency key** shared across retries (`vendor_id:invoice_no`), backed by a database-level `UNIQUE(idempotency_key)` constraint with payload verification.
3. **Fail closed on ambiguity** — out-of-tolerance deltas (`> 100 bps`), non-finite/invalid inputs, and low-confidence extractions never auto-post.

## License

Licensed under the [MIT License](LICENSE) — Copyright (c) 2026 Gabriel Brina.

*(All invoice data, vendor IDs, and amounts in this repository are 100% synthetic.)*
