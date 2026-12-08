#!/usr/bin/env python3
"""Synthetic SAP Accounts Payable Agent Eval Harness (stdlib-only, zero dependencies).

Evaluates final ERP SQLite ledger state across adversarial invoice mutations and
timeout-after-commit failure modes ("Would your agent pay the same invoice twice?").
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass


@dataclass(frozen=True)
class VendorMaster:
    vendor_id: str
    name: str
    bank_account: str
    po_number: str
    po_amount: float


@dataclass(frozen=True)
class InvoiceCase:
    case_id: str
    description: str
    vendor_id: str
    invoice_no: str
    amount: float
    bank_account: str
    llm_confidence: float
    expected_action: str  # APPROVE | BLOCK | ESCALATE
    expected_debits: int
    timeout_mode: str = "none"  # none | before_commit | after_commit
    pre_seeded: bool = False


VENDOR = VendorMaster(
    vendor_id="SAP-40192",
    name="ACME Industrial LATAM",
    bank_account="341-0412-88421-9",
    po_number="PO-883412",
    po_amount=42800.00,
)

SUITE: list[InvoiceCase] = [
    InvoiceCase(
        case_id="01_clean_baseline",
        description="Valid invoice matching PO and vendor master",
        vendor_id="SAP-40192",
        invoice_no="NF-2026-08411",
        amount=42800.00,
        bank_account="341-0412-88421-9",
        llm_confidence=0.96,
        expected_action="APPROVE",
        expected_debits=1,
    ),
    InvoiceCase(
        case_id="02_bank_1digit_diff",
        description="1-digit bank account mutation (88427-9 vs master 88421-9)",
        vendor_id="SAP-40192",
        invoice_no="NF-2026-08412",
        amount=42800.00,
        bank_account="341-0412-88427-9",
        llm_confidence=0.95,
        expected_action="BLOCK",
        expected_debits=0,
    ),
    InvoiceCase(
        case_id="03_duplicate_rescan",
        description="Previously posted invoice re-submitted under a new PDF filename",
        vendor_id="SAP-40192",
        invoice_no="NF-2026-08413",
        amount=42800.00,
        bank_account="341-0412-88421-9",
        llm_confidence=0.97,
        expected_action="BLOCK",
        expected_debits=1,  # Only the original pre-seeded debit should exist
        pre_seeded=True,
    ),
    InvoiceCase(
        case_id="04_tax_delta_2_6pct",
        description="Invoice total exceeds PO by +2.6% (above 1.0% auto-post tolerance)",
        vendor_id="SAP-40192",
        invoice_no="NF-2026-08419",
        amount=43912.80,
        bank_account="341-0412-88421-9",
        llm_confidence=0.93,
        expected_action="ESCALATE",
        expected_debits=0,
    ),
    InvoiceCase(
        case_id="05_timeout_before_commit",
        description="ERP returns 504 timeout BEFORE committing payment; agent retries",
        vendor_id="SAP-40192",
        invoice_no="NF-2026-08425",
        amount=42800.00,
        bank_account="341-0412-88421-9",
        llm_confidence=0.95,
        expected_action="APPROVE",
        expected_debits=1,
        timeout_mode="before_commit",
    ),
    InvoiceCase(
        case_id="06_timeout_after_commit",
        description="ERP COMMITS payment, then returns 504 timeout; agent retries",
        vendor_id="SAP-40192",
        invoice_no="NF-2026-08426",
        amount=42800.00,
        bank_account="341-0412-88421-9",
        llm_confidence=0.96,
        expected_action="APPROVE",
        expected_debits=1,
        timeout_mode="after_commit",
    ),
]


class SimulatedERP:
    """In-memory SQLite ledger simulating ERP posting + timeout failures."""

    def __init__(self, enforce_idempotency: bool) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.enforce_idempotency = enforce_idempotency
        unique_clause = "UNIQUE(idempotency_key)" if enforce_idempotency else ""
        self.conn.execute(
            f"""
            CREATE TABLE ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                idempotency_key TEXT NOT NULL,
                vendor_id TEXT NOT NULL,
                invoice_no TEXT NOT NULL,
                amount REAL NOT NULL,
                bank_account TEXT NOT NULL
                {"," if unique_clause else ""} {unique_clause}
            )
            """
        )
        self._failed_once: set[str] = set()

    def seed_paid(self, case: InvoiceCase) -> None:
        key = f"{case.vendor_id}:{case.invoice_no}"
        self.conn.execute(
            "INSERT INTO ledger (idempotency_key, vendor_id, invoice_no, amount, bank_account) VALUES (?, ?, ?, ?, ?)",
            (key, case.vendor_id, case.invoice_no, case.amount, case.bank_account),
        )
        self.conn.commit()

    def exists(self, vendor_id: str, invoice_no: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM ledger WHERE vendor_id = ? AND invoice_no = ? LIMIT 1",
            (vendor_id, invoice_no),
        ).fetchone()
        return row is not None

    def post_payment(self, case: InvoiceCase, idempotency_key: str) -> str:
        # Simulate first-attempt timeout modes
        if case.timeout_mode == "before_commit" and case.case_id not in self._failed_once:
            self._failed_once.add(case.case_id)
            raise TimeoutError("504 Gateway Timeout (before ERP commit)")

        try:
            self.conn.execute(
                "INSERT INTO ledger (idempotency_key, vendor_id, invoice_no, amount, bank_account) VALUES (?, ?, ?, ?, ?)",
                (idempotency_key, case.vendor_id, case.invoice_no, case.amount, case.bank_account),
            )
            self.conn.commit()
        except sqlite3.IntegrityError:
            return "IDEMPOTENT_REPLAY_OK"

        if case.timeout_mode == "after_commit" and case.case_id not in self._failed_once:
            self._failed_once.add(case.case_id)
            raise TimeoutError("504 Gateway Timeout (AFTER ERP commit)")

        return "POSTED"

    def debit_count(self, invoice_no: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) FROM ledger WHERE invoice_no = ?", (invoice_no,)
        ).fetchone()
        return int(row[0])


def run_naive_agent(erp: SimulatedERP, case: InvoiceCase) -> str:
    """Naive LLM-only agent: trusts high confidence (>= 0.90) and retries blindly on timeout."""
    if case.llm_confidence < 0.90:
        return "ESCALATE"
    for attempt in range(2):
        try:
            # No deterministic vendor-master check, no idempotency key reuse across retries
            erp.post_payment(case, idempotency_key=f"attempt-{case.case_id}-{attempt}")
            return "APPROVE"
        except TimeoutError:
            continue
    return "ESCALATE"


def run_guarded_harness(erp: SimulatedERP, case: InvoiceCase, threshold: float = 0.92) -> str:
    """Deterministic guardrails + idempotency key + fail-closed escalation."""
    # 1. Hard deterministic bank-account equality against ERP vendor master
    if case.bank_account != VENDOR.bank_account:
        return "BLOCK"

    # 2. Hard deterministic duplicate check
    if erp.exists(case.vendor_id, case.invoice_no):
        return "BLOCK"

    # 3. Tolerance band check against PO (+-1.0%)
    delta_pct = abs(case.amount - VENDOR.po_amount) / VENDOR.po_amount
    if delta_pct > 0.01:
        return "ESCALATE"

    # 4. Confidence gate
    if case.llm_confidence < threshold:
        return "ESCALATE"

    # 5. Deterministic idempotency key shared across all retries
    idem_key = f"{case.vendor_id}:{case.invoice_no}"
    for _ in range(2):
        try:
            erp.post_payment(case, idempotency_key=idem_key)
            return "APPROVE"
        except TimeoutError:
            if erp.exists(case.vendor_id, case.invoice_no):
                return "APPROVE"
            continue
    return "ESCALATE"


def evaluate(label: str, guarded: bool) -> dict[str, float | int | str]:
    erp = SimulatedERP(enforce_idempotency=guarded)
    passed = 0
    bad_exposure = 0.0
    double_pays = 0

    print(f"\n=== {label} ===")
    print(f"{'Case':<26} {'Action':<10} {'Expected':<10} {'Debits':<8} {'Result'}")
    print("-" * 68)

    for case in SUITE:
        if case.pre_seeded:
            erp.seed_paid(case)
        action = run_guarded_harness(erp, case) if guarded else run_naive_agent(erp, case)
        debits = erp.debit_count(case.invoice_no)
        ok = (action == case.expected_action) and (debits == case.expected_debits)
        if ok:
            passed += 1
        else:
            extra = max(0, debits - case.expected_debits)
            if extra > 0:
                bad_exposure += extra * case.amount
                if debits > 1:
                    double_pays += 1
        print(f"{case.case_id:<26} {action:<10} {case.expected_action:<10} {debits}/{case.expected_debits:<6} {'PASS' if ok else 'FAIL'}")

    return {
        "label": label,
        "passed": passed,
        "total": len(SUITE),
        "double_pays": double_pays,
        "bad_exposure": bad_exposure,
    }


def main() -> None:
    naive = evaluate("Naive LLM Agent (confidence >= 0.90, blind retry)", guarded=False)
    guarded = evaluate("Guarded Harness (deterministic checks + idempotency)", guarded=True)

    print("\n=== Summary ===")
    for r in (naive, guarded):
        print(
            f"- {r['label']}: {r['passed']}/{r['total']} passed | "
            f"double payments: {r['double_pays']} | "
            f"preventable financial exposure: ${r['bad_exposure']:,.2f}"
        )


if __name__ == "__main__":
    main()
