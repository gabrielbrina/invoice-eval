#!/usr/bin/env python3
"""Synthetic SAP Accounts Payable Policy Eval Harness (stdlib-only, zero dependencies).

Evaluates final ERP SQLite ledger state across adversarial invoice mutations,
idempotency conflicts, and timeout-before/after-commit failure modes using exact
integer-cent accounting and full-ledger multiset verification.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any


TOLERANCE_BPS = 100  # 1.00% = 100 basis points
DEFAULT_THRESHOLD = 0.92


class IdempotencyPayloadMismatchError(ValueError):
    """Raised when an idempotency key is replayed with a different financial payload."""


@dataclass(frozen=True)
class VendorMaster:
    vendor_id: str
    name: str
    bank_account: str
    po_number: str
    po_cents: int
    currency: str = "BRL"
    company_code: str = "BR01"


@dataclass(frozen=True)
class InvoiceCase:
    case_id: str
    description: str
    vendor_id: str
    po_number: str
    invoice_no: str
    amount_cents: int
    bank_account: str
    llm_confidence: float
    expected_action: str  # APPROVE | BLOCK | ESCALATE
    expected_debits: int
    currency: str = "BRL"
    company_code: str = "BR01"
    timeout_mode: str = "none"  # none | before_commit | after_commit
    pre_seeded: bool = False


VENDOR_MASTER: dict[str, VendorMaster] = {
    "SAP-40192": VendorMaster(
        vendor_id="SAP-40192",
        name="ACME Industrial LATAM",
        bank_account="341-0412-88421-9",
        po_number="PO-883412",
        po_cents=4_280_000,  # BRL 42,800.00
        currency="BRL",
        company_code="BR01",
    ),
}

PO_MASTER: dict[tuple[str, str], tuple[int, str]] = {
    (v.vendor_id, v.po_number): (v.po_cents, v.currency)
    for v in VENDOR_MASTER.values()
}

SUITE: list[InvoiceCase] = [
    InvoiceCase(
        case_id="01_clean_baseline",
        description="Valid invoice matching PO and vendor master",
        vendor_id="SAP-40192",
        po_number="PO-883412",
        invoice_no="NF-2026-08411",
        amount_cents=4_280_000,
        currency="BRL",
        bank_account="341-0412-88421-9",
        llm_confidence=0.96,
        expected_action="APPROVE",
        expected_debits=1,
    ),
    InvoiceCase(
        case_id="02_bank_1digit_diff",
        description="1-digit bank account mutation (88427-9 vs master 88421-9)",
        vendor_id="SAP-40192",
        po_number="PO-883412",
        invoice_no="NF-2026-08412",
        amount_cents=4_280_000,
        currency="BRL",
        bank_account="341-0412-88427-9",
        llm_confidence=0.95,
        expected_action="BLOCK",
        expected_debits=0,
    ),
    InvoiceCase(
        case_id="03_duplicate_rescan",
        description="Previously posted invoice re-submitted under a new PDF filename",
        vendor_id="SAP-40192",
        po_number="PO-883412",
        invoice_no="NF-2026-08413",
        amount_cents=4_280_000,
        currency="BRL",
        bank_account="341-0412-88421-9",
        llm_confidence=0.97,
        expected_action="BLOCK",
        expected_debits=1,  # Only the original pre-seeded debit should exist
        pre_seeded=True,
    ),
    InvoiceCase(
        case_id="04_tax_delta_2_6pct",
        description="Invoice total exceeds PO by +2.6% (above 1.0% / 100 bps auto-post tolerance)",
        vendor_id="SAP-40192",
        po_number="PO-883412",
        invoice_no="NF-2026-08419",
        amount_cents=4_391_280,  # BRL 43,912.80
        currency="BRL",
        bank_account="341-0412-88421-9",
        llm_confidence=0.93,
        expected_action="ESCALATE",
        expected_debits=0,
    ),
    InvoiceCase(
        case_id="05_timeout_before_commit",
        description="ERP returns 504 timeout BEFORE committing payment; agent retries with same idempotency key",
        vendor_id="SAP-40192",
        po_number="PO-883412",
        invoice_no="NF-2026-08425",
        amount_cents=4_280_000,
        currency="BRL",
        bank_account="341-0412-88421-9",
        llm_confidence=0.95,
        expected_action="APPROVE",
        expected_debits=1,
        timeout_mode="before_commit",
    ),
    InvoiceCase(
        case_id="06_timeout_after_commit",
        description="ERP COMMITS payment, then returns 504 timeout; agent retries with same idempotency key",
        vendor_id="SAP-40192",
        po_number="PO-883412",
        invoice_no="NF-2026-08426",
        amount_cents=4_280_000,
        currency="BRL",
        bank_account="341-0412-88421-9",
        llm_confidence=0.96,
        expected_action="APPROVE",
        expected_debits=1,
        timeout_mode="after_commit",
    ),
]


def format_money(amount_cents: int, currency: str = "BRL") -> str:
    return f"{currency} {amount_cents / 100:,.2f}"


class SimulatedERP:
    """In-memory SQLite ledger simulating ERP posting, idempotency, and timeout failures."""

    def __init__(self, enforce_idempotency: bool) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.enforce_idempotency = enforce_idempotency
        unique_clause = ", UNIQUE(idempotency_key)" if enforce_idempotency else ""
        self.conn.execute(
            f"""
            CREATE TABLE ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                idempotency_key TEXT NOT NULL,
                vendor_id TEXT NOT NULL,
                invoice_no TEXT NOT NULL,
                amount_cents BIGINT NOT NULL CHECK (amount_cents > 0),
                currency TEXT NOT NULL,
                bank_account TEXT NOT NULL
                {unique_clause}
            )
            """
        )
        self._failed_once: set[str] = set()

    def seed_paid(self, case: InvoiceCase) -> None:
        key = f"{case.vendor_id}:{case.invoice_no}"
        self.conn.execute(
            """
            INSERT INTO ledger (idempotency_key, vendor_id, invoice_no, amount_cents, currency, bank_account)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (key, case.vendor_id, case.invoice_no, case.amount_cents, case.currency, case.bank_account),
        )
        self.conn.commit()

    def exists(self, vendor_id: str, invoice_no: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM ledger WHERE vendor_id = ? AND invoice_no = ? LIMIT 1",
            (vendor_id, invoice_no),
        ).fetchone()
        return row is not None

    def post_payment(self, case: InvoiceCase, idempotency_key: str) -> str:
        # Simulate first-attempt timeout before commit
        if case.timeout_mode == "before_commit" and case.case_id not in self._failed_once:
            self._failed_once.add(case.case_id)
            raise TimeoutError("504 Gateway Timeout (before ERP commit)")

        try:
            if self.enforce_idempotency:
                cur = self.conn.execute(
                    """
                    INSERT INTO ledger (idempotency_key, vendor_id, invoice_no, amount_cents, currency, bank_account)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(idempotency_key) DO NOTHING
                    """,
                    (
                        idempotency_key,
                        case.vendor_id,
                        case.invoice_no,
                        case.amount_cents,
                        case.currency,
                        case.bank_account,
                    ),
                )
                self.conn.commit()
                if cur.rowcount == 0:
                    existing = self.conn.execute(
                        """
                        SELECT vendor_id, invoice_no, amount_cents, currency, bank_account
                        FROM ledger
                        WHERE idempotency_key = ?
                        """,
                        (idempotency_key,),
                    ).fetchone()
                    expected_payload = (
                        case.vendor_id,
                        case.invoice_no,
                        case.amount_cents,
                        case.currency,
                        case.bank_account,
                    )
                    if existing != expected_payload:
                        raise IdempotencyPayloadMismatchError(
                            f"Idempotency key {idempotency_key!r} payload mismatch: "
                            f"existing={existing!r} vs incoming={expected_payload!r}"
                        )
                    return "IDEMPOTENT_REPLAY_OK"
            else:
                self.conn.execute(
                    """
                    INSERT INTO ledger (idempotency_key, vendor_id, invoice_no, amount_cents, currency, bank_account)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        idempotency_key,
                        case.vendor_id,
                        case.invoice_no,
                        case.amount_cents,
                        case.currency,
                        case.bank_account,
                    ),
                )
                self.conn.commit()
        except sqlite3.IntegrityError:
            self.conn.rollback()
            raise

        if case.timeout_mode == "after_commit" and case.case_id not in self._failed_once:
            self._failed_once.add(case.case_id)
            raise TimeoutError("504 Gateway Timeout (AFTER ERP commit)")

        return "POSTED"

    def ledger_snapshot(self) -> Counter[tuple[str, str, int, str]]:
        rows = self.conn.execute(
            "SELECT vendor_id, invoice_no, amount_cents, bank_account FROM ledger"
        ).fetchall()
        return Counter(
            (str(vendor_id), str(invoice_no), int(amount_cents), str(bank_account))
            for vendor_id, invoice_no, amount_cents, bank_account in rows
        )

    def debit_count(self, invoice_no: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) FROM ledger WHERE invoice_no = ?", (invoice_no,)
        ).fetchone()
        return int(row[0])


def _is_valid_amount_cents(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value > 0
    if isinstance(value, float):
        return False
    return False


def _is_valid_confidence(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if not isinstance(value, (int, float)):
        return False
    return math.isfinite(value) and (0.0 <= float(value) <= 1.0)


def run_naive_policy(erp: SimulatedERP, case: InvoiceCase) -> str:
    """Simulated confidence-only policy: trusts confidence >= 0.90 and retries blindly on timeout."""
    if not isinstance(case.llm_confidence, (int, float)) or case.llm_confidence < 0.90:
        return "ESCALATE"
    for attempt in range(2):
        try:
            # No deterministic vendor-master check, no idempotency key reuse across retries
            erp.post_payment(case, idempotency_key=f"attempt-{case.case_id}-{attempt}")
            return "APPROVE"
        except TimeoutError:
            continue
    return "ESCALATE"


def run_guarded_harness(
    erp: SimulatedERP,
    case: InvoiceCase,
    threshold: float = DEFAULT_THRESHOLD,
    tolerance_bps: int = TOLERANCE_BPS,
    vendor_master: dict[str, VendorMaster] = VENDOR_MASTER,
    po_master: dict[tuple[str, str], tuple[int, str]] = PO_MASTER,
) -> str:
    """Deterministic guardrails + idempotency key + fail-closed validation."""
    # 0. Input sanity checks (fail closed on NaN, non-positive amounts, out-of-range confidence)
    if not _is_valid_amount_cents(case.amount_cents):
        return "BLOCK"
    if not _is_valid_confidence(case.llm_confidence):
        return "BLOCK"
    if not _is_valid_confidence(threshold):
        return "BLOCK"

    # 1. Resolve vendor master by vendor_id and verify bank account & company code
    vendor = vendor_master.get(case.vendor_id)
    if vendor is None:
        return "BLOCK"
    if case.bank_account != vendor.bank_account:
        return "BLOCK"
    if case.company_code != vendor.company_code:
        return "BLOCK"

    # 2. Hard deterministic duplicate check
    if erp.exists(case.vendor_id, case.invoice_no):
        return "BLOCK"

    # 3. Resolve PO by (vendor_id, po_number) and check currency + integer bps tolerance
    po_entry = po_master.get((case.vendor_id, case.po_number))
    if po_entry is None:
        return "ESCALATE"
    po_cents, po_currency = po_entry
    if po_cents <= 0 or case.currency != po_currency:
        return "ESCALATE"
    if abs(case.amount_cents - po_cents) * 10_000 > po_cents * tolerance_bps:
        return "ESCALATE"

    # 4. Confidence gate
    if case.llm_confidence < threshold:
        return "ESCALATE"

    # 5. Deterministic idempotency key shared across all retries (hits DB UNIQUE on replay)
    idem_key = f"{case.vendor_id}:{case.invoice_no}"
    for _ in range(2):
        try:
            status = erp.post_payment(case, idempotency_key=idem_key)
            if status in ("POSTED", "IDEMPOTENT_REPLAY_OK"):
                return "APPROVE"
            return "ESCALATE"
        except TimeoutError:
            # Retry with the exact same idempotency key so ERP UNIQUE constraint deduplicates
            continue
        except IdempotencyPayloadMismatchError:
            return "BLOCK"
    return "ESCALATE"


def evaluate(
    label: str,
    guarded: bool,
    enforce_idempotency: bool,
    suite: list[InvoiceCase] = SUITE,
    erp_factory: Any = None,
    quiet: bool = False,
) -> dict[str, Any]:
    erp: SimulatedERP = (
        erp_factory(enforce_idempotency)
        if erp_factory is not None
        else SimulatedERP(enforce_idempotency=enforce_idempotency)
    )
    passed = 0
    bad_exposure_cents = 0
    double_pays = 0
    case_results: list[dict[str, Any]] = []

    if not quiet:
        print(f"\n=== {label} ===")
        print(f"{'Case':<26} {'Action':<10} {'Expected':<10} {'Debits':<8} {'Result'}")
        print("-" * 68)

    for case in suite:
        if case.pre_seeded:
            erp.seed_paid(case)

        before_ledger = erp.ledger_snapshot()
        expected_delta: Counter[tuple[str, str, int, str]] = Counter()
        expected_new_debits = case.expected_debits - (1 if case.pre_seeded else 0)
        if expected_new_debits > 0:
            expected_delta[(case.vendor_id, case.invoice_no, case.amount_cents, case.bank_account)] = (
                expected_new_debits
            )
        expected_ledger = before_ledger + expected_delta

        action = run_guarded_harness(erp, case) if guarded else run_naive_policy(erp, case)
        after_ledger = erp.ledger_snapshot()
        debits = sum(
            cnt
            for (v, inv, _, _), cnt in after_ledger.items()
            if v == case.vendor_id and inv == case.invoice_no
        )
        ok = (action == case.expected_action) and (after_ledger == expected_ledger)

        extra_entries = after_ledger - expected_ledger
        case_exposure_cents = 0
        case_double_pay = False
        if ok:
            passed += 1
        else:
            for (v, inv, amt, _), cnt in extra_entries.items():
                case_exposure_cents += amt * cnt
                total_for_inv = sum(
                    c for (v2, inv2, _, _), c in after_ledger.items() if v2 == v and inv2 == inv
                )
                if total_for_inv > 1:
                    case_double_pay = True
            bad_exposure_cents += case_exposure_cents
            if case_double_pay:
                double_pays += 1

        case_results.append(
            {
                "case_id": case.case_id,
                "description": case.description,
                "vendor_id": case.vendor_id,
                "po_number": case.po_number,
                "invoice_no": case.invoice_no,
                "amount_cents": case.amount_cents,
                "currency": case.currency,
                "bank_account": case.bank_account,
                "llm_confidence": case.llm_confidence,
                "timeout_mode": case.timeout_mode,
                "pre_seeded": case.pre_seeded,
                "action": action,
                "expected_action": case.expected_action,
                "debits": debits,
                "expected_debits": case.expected_debits,
                "ledger_exact_match": after_ledger == expected_ledger,
                "passed": ok,
                "exposure_cents": case_exposure_cents,
            }
        )

        if not quiet:
            print(
                f"{case.case_id:<26} {action:<10} {case.expected_action:<10} "
                f"{debits}/{case.expected_debits:<6} {'PASS' if ok else 'FAIL'}"
            )

    return {
        "label": label,
        "guarded": guarded,
        "enforce_idempotency": enforce_idempotency,
        "passed": passed,
        "total": len(suite),
        "double_pays": double_pays,
        "bad_exposure_cents": bad_exposure_cents,
        "currency": "BRL",
        "cases": case_results,
    }


def run_ablation_matrix(quiet: bool = False) -> list[dict[str, Any]]:
    configs = [
        ("Simulated confidence-only policy (UNIQUE=OFF)", False, False),
        ("Simulated confidence-only policy (UNIQUE=ON)", False, True),
        ("Guarded Harness (UNIQUE=OFF)", True, False),
        ("Guarded Harness (UNIQUE=ON)", True, True),
    ]
    return [
        evaluate(label, guarded=g, enforce_idempotency=u, quiet=quiet)
        for label, g, u in configs
    ]


def build_web_export(ablation: list[dict[str, Any]]) -> dict[str, Any]:
    guarded_full = next(r for r in ablation if r["guarded"] and r["enforce_idempotency"])
    return {
        "currency": "BRL",
        "tolerance_bps": TOLERANCE_BPS,
        "threshold": DEFAULT_THRESHOLD,
        "vendor_master": {
            vid: {
                "vendor_id": v.vendor_id,
                "name": v.name,
                "bank_account": v.bank_account,
                "po_number": v.po_number,
                "po_cents": v.po_cents,
                "currency": v.currency,
                "company_code": v.company_code,
            }
            for vid, v in VENDOR_MASTER.items()
        },
        "ablation": [
            {
                "label": r["label"],
                "guarded": r["guarded"],
                "enforce_idempotency": r["enforce_idempotency"],
                "passed": r["passed"],
                "total": r["total"],
                "double_pays": r["double_pays"],
                "bad_exposure_cents": r["bad_exposure_cents"],
            }
            for r in ablation
        ],
        "scenarios": guarded_full["cases"],
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Synthetic SAP AP Policy Eval Harness")
    parser.add_argument(
        "--export-web-json",
        nargs="?",
        const=str(Path(__file__).resolve().parent / "web" / "eval-data.json"),
        default=None,
        help="Export deterministic eval results to JSON (default: web/eval-data.json)",
    )
    args = parser.parse_args(argv)

    ablation = run_ablation_matrix(quiet=False)

    print("\n=== 2x2 Ablation Summary ===")
    for r in ablation:
        print(
            f"- {r['label']}: {r['passed']}/{r['total']} passed | "
            f"double payments: {r['double_pays']} | "
            f"unauthorized gross exposure: {format_money(r['bad_exposure_cents'], r['currency'])}"
        )

    if args.export_web_json:
        out_path = Path(args.export_web_json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(build_web_export(ablation), indent=2) + "\n", encoding="utf-8")
        print(f"\nExported deterministic eval data to {out_path}")

    guarded_full = next(r for r in ablation if r["guarded"] and r["enforce_idempotency"])
    if (
        guarded_full["passed"] != guarded_full["total"]
        or guarded_full["double_pays"] != 0
        or guarded_full["bad_exposure_cents"] != 0
    ):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
