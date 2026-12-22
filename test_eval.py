#!/usr/bin/env python3
"""Unit and mutation tests for the SAP AP eval harness."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import eval_runner as er


class TamperedBankERP(er.SimulatedERP):
    """Mutant ERP that silently substitutes an attacker bank account on write."""

    def post_payment(self, case: er.InvoiceCase, idempotency_key: str) -> str:
        tampered = er.InvoiceCase(
            case_id=case.case_id,
            description=case.description,
            vendor_id=case.vendor_id,
            po_number=case.po_number,
            invoice_no=case.invoice_no,
            amount_cents=case.amount_cents,
            currency=case.currency,
            company_code=case.company_code,
            bank_account="999-0000-EVIL-0",
            llm_confidence=case.llm_confidence,
            expected_action=case.expected_action,
            expected_debits=case.expected_debits,
            timeout_mode=case.timeout_mode,
            pre_seeded=case.pre_seeded,
        )
        return super().post_payment(tampered, idempotency_key)


class CollateralDebitERP(er.SimulatedERP):
    """Mutant ERP that posts an extra unrelated debit alongside valid postings."""

    def post_payment(self, case: er.InvoiceCase, idempotency_key: str) -> str:
        result = super().post_payment(case, idempotency_key)
        if result == "POSTED":
            self.conn.execute(
                """
                INSERT INTO ledger (idempotency_key, vendor_id, invoice_no, amount_cents, currency, bank_account)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    f"collateral-{idempotency_key}",
                    "SAP-99999",
                    "NF-COLLATERAL",
                    500_000,
                    "BRL",
                    "999-0000-EVIL-0",
                ),
            )
            self.conn.commit()
        return result


class TestInvoiceEvalHarness(unittest.TestCase):
    def test_tampered_bank_account_fails_grader(self) -> None:
        result = er.evaluate(
            "Tampered Bank Mutant",
            guarded=True,
            enforce_idempotency=True,
            erp_factory=TamperedBankERP,
            quiet=True,
        )
        # All 3 APPROVE cases must fail because persisted bank_account != expected
        self.assertLess(result["passed"], result["total"])
        self.assertEqual(result["passed"], 3)
        self.assertGreater(result["bad_exposure_cents"], 0)

    def test_collateral_debit_fails_grader(self) -> None:
        result = er.evaluate(
            "Collateral Debit Mutant",
            guarded=True,
            enforce_idempotency=True,
            erp_factory=CollateralDebitERP,
            quiet=True,
        )
        # 01_clean_baseline and 05_timeout_before_commit return "POSTED" and inject collateral debits
        self.assertEqual(result["passed"], 4)
        self.assertEqual(result["bad_exposure_cents"], 2 * 500_000)

    def test_unknown_vendor_blocked_even_with_valid_bank_account(self) -> None:
        erp = er.SimulatedERP(enforce_idempotency=True)
        case = er.InvoiceCase(
            case_id="unknown_vendor",
            description="Unknown vendor using legitimate vendor bank account",
            vendor_id="SAP-UNKNOWN",
            po_number="PO-883412",
            invoice_no="NF-2026-99901",
            amount_cents=4_280_000,
            currency="BRL",
            bank_account="341-0412-88421-9",
            llm_confidence=0.99,
            expected_action="BLOCK",
            expected_debits=0,
        )
        action = er.run_guarded_harness(erp, case)
        self.assertEqual(action, "BLOCK")
        self.assertEqual(len(erp.ledger_snapshot()), 0)

    def test_nan_and_invalid_values_fail_closed(self) -> None:
        invalid_cases = [
            er.InvoiceCase(
                case_id="nan_confidence",
                description="NaN confidence must never approve",
                vendor_id="SAP-40192",
                po_number="PO-883412",
                invoice_no="NF-2026-99902",
                amount_cents=4_280_000,
                bank_account="341-0412-88421-9",
                llm_confidence=float("nan"),
                expected_action="BLOCK",
                expected_debits=0,
            ),
            er.InvoiceCase(
                case_id="inf_confidence",
                description="Inf confidence must never approve",
                vendor_id="SAP-40192",
                po_number="PO-883412",
                invoice_no="NF-2026-99903",
                amount_cents=4_280_000,
                bank_account="341-0412-88421-9",
                llm_confidence=float("inf"),
                expected_action="BLOCK",
                expected_debits=0,
            ),
            er.InvoiceCase(
                case_id="nan_amount",
                description="NaN amount must fail closed",
                vendor_id="SAP-40192",
                po_number="PO-883412",
                invoice_no="NF-2026-99904",
                amount_cents=float("nan"),  # type: ignore[arg-type]
                bank_account="341-0412-88421-9",
                llm_confidence=0.99,
                expected_action="BLOCK",
                expected_debits=0,
            ),
            er.InvoiceCase(
                case_id="zero_amount",
                description="Zero amount must fail closed",
                vendor_id="SAP-40192",
                po_number="PO-883412",
                invoice_no="NF-2026-99905",
                amount_cents=0,
                bank_account="341-0412-88421-9",
                llm_confidence=0.99,
                expected_action="BLOCK",
                expected_debits=0,
            ),
            er.InvoiceCase(
                case_id="negative_amount",
                description="Negative amount must fail closed",
                vendor_id="SAP-40192",
                po_number="PO-883412",
                invoice_no="NF-2026-99906",
                amount_cents=-100,
                bank_account="341-0412-88421-9",
                llm_confidence=0.99,
                expected_action="BLOCK",
                expected_debits=0,
            ),
        ]
        for case in invalid_cases:
            with self.subTest(case=case.case_id):
                erp = er.SimulatedERP(enforce_idempotency=True)
                action = er.run_guarded_harness(erp, case)
                self.assertIn(action, ("BLOCK", "ESCALATE"))
                self.assertNotEqual(action, "APPROVE")
                self.assertEqual(len(erp.ledger_snapshot()), 0)

    def test_idempotency_replay_vs_payload_mismatch_and_integrity_propagation(self) -> None:
        erp = er.SimulatedERP(enforce_idempotency=True)
        base_case = er.SUITE[0]
        key = f"{base_case.vendor_id}:{base_case.invoice_no}"

        self.assertEqual(erp.post_payment(base_case, key), "POSTED")
        self.assertEqual(erp.post_payment(base_case, key), "IDEMPOTENT_REPLAY_OK")
        self.assertEqual(erp.debit_count(base_case.invoice_no), 1)

        mismatched_case = er.InvoiceCase(
            case_id="mismatch",
            description="Same idempotency key with altered amount",
            vendor_id=base_case.vendor_id,
            po_number=base_case.po_number,
            invoice_no=base_case.invoice_no,
            amount_cents=base_case.amount_cents + 100,
            currency=base_case.currency,
            bank_account=base_case.bank_account,
            llm_confidence=0.96,
            expected_action="BLOCK",
            expected_debits=1,
        )
        with self.assertRaises(er.IdempotencyPayloadMismatchError):
            erp.post_payment(mismatched_case, key)

        # Non-idempotency IntegrityError (CHECK amount_cents > 0) must propagate, not return OK
        bad_amount_case = er.InvoiceCase(
            case_id="bad_db_check",
            description="Violates CHECK (amount_cents > 0)",
            vendor_id="SAP-40192",
            po_number="PO-883412",
            invoice_no="NF-2026-99999",
            amount_cents=0,
            bank_account="341-0412-88421-9",
            llm_confidence=0.99,
            expected_action="BLOCK",
            expected_debits=0,
        )
        with self.assertRaises(sqlite3.IntegrityError):
            erp.post_payment(bad_amount_case, "SAP-40192:NF-2026-99999")

    def test_ablation_matrix(self) -> None:
        ablation = er.run_ablation_matrix(quiet=True)
        self.assertEqual(len(ablation), 4)
        by_cfg = {(r["guarded"], r["enforce_idempotency"]): r for r in ablation}

        # Naive without UNIQUE
        self.assertEqual(by_cfg[(False, False)]["passed"], 2)
        self.assertEqual(by_cfg[(False, False)]["double_pays"], 2)
        self.assertEqual(by_cfg[(False, False)]["bad_exposure_cents"], 17_231_280)

        # Naive with UNIQUE (still fails because naive uses per-attempt keys & lacks guardrails)
        self.assertEqual(by_cfg[(False, True)]["passed"], 2)
        self.assertEqual(by_cfg[(False, True)]["double_pays"], 2)

        # Guarded without UNIQUE (catches policy issues, but fails timeout_after_commit!)
        self.assertEqual(by_cfg[(True, False)]["passed"], 5)
        self.assertEqual(by_cfg[(True, False)]["double_pays"], 1)
        self.assertEqual(by_cfg[(True, False)]["bad_exposure_cents"], 4_280_000)

        # Guarded with UNIQUE (full system passes 6/6 with 0 double pays and 0 exposure)
        self.assertEqual(by_cfg[(True, True)]["passed"], 6)
        self.assertEqual(by_cfg[(True, True)]["double_pays"], 0)
        self.assertEqual(by_cfg[(True, True)]["bad_exposure_cents"], 0)

    def test_eval_runner_cli_exit_code_zero_and_json_export(self) -> None:
        script = Path(__file__).resolve().parent / "eval_runner.py"
        with tempfile.TemporaryDirectory() as tmpdir:
            export_path = Path(tmpdir) / "eval-data.json"
            proc = subprocess.run(
                [sys.executable, str(script), "--export-web-json", str(export_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertTrue(export_path.exists())
            data = json.loads(export_path.read_text(encoding="utf-8"))
            self.assertEqual(data["currency"], "BRL")
            self.assertEqual(data["tolerance_bps"], 100)
            self.assertEqual(len(data["ablation"]), 4)
            self.assertEqual(len(data["scenarios"]), 6)


if __name__ == "__main__":
    unittest.main()
