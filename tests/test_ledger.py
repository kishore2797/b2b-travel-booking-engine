"""Unit tests for the SQLite ACID multi-currency wallet and escrow ledger."""

from __future__ import annotations

import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from src.ledger import (
    IdempotencyConflictError,
    InsufficientFundsError,
    InvalidHoldStateError,
    Ledger,
    LedgerError,
    WalletNotFoundError,
)


class TestLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.ledger = Ledger(":memory:")

    def tearDown(self) -> None:
        self.ledger.close()

    def test_credit_and_balance_multi_currency(self) -> None:
        self.ledger.credit("AGN-1", "AED", Decimal("1500.50"), "k-1")
        self.ledger.credit("AGN-1", "USD", Decimal("250.00"), "k-2")

        aed = self.ledger.get_balance("AGN-1", "AED")
        usd = self.ledger.get_balance("AGN-1", "USD")
        self.assertEqual(aed.available, Decimal("1500.50"))
        self.assertEqual(aed.escrow, Decimal("0.00"))
        self.assertEqual(usd.available, Decimal("250.00"))

    def test_debit_prevents_overdraft(self) -> None:
        self.ledger.credit("AGN-1", "AED", Decimal("100.00"), "k-1")
        with self.assertRaises(InsufficientFundsError):
            self.ledger.debit("AGN-1", "AED", Decimal("100.01"), "k-2")
        bal = self.ledger.get_balance("AGN-1", "AED")
        self.assertEqual(bal.available, Decimal("100.00"))

    def test_idempotent_replay_prevents_double_charge(self) -> None:
        self.ledger.credit("AGN-1", "AED", Decimal("500.00"), "topup-1")
        first = self.ledger.debit("AGN-1", "AED", Decimal("120.00"), "debit-1")
        replay = self.ledger.debit("AGN-1", "AED", Decimal("120.00"), "debit-1")

        self.assertFalse(first.idempotent_replay)
        self.assertTrue(replay.idempotent_replay)
        self.assertEqual(first.entry_id, replay.entry_id)
        self.assertEqual(
            self.ledger.get_balance("AGN-1", "AED").available, Decimal("380.00")
        )

    def test_idempotency_conflict_raises(self) -> None:
        self.ledger.credit("AGN-1", "AED", Decimal("500.00"), "topup-1")
        with self.assertRaises(IdempotencyConflictError):
            self.ledger.credit("AGN-1", "AED", Decimal("600.00"), "topup-1")

    def test_hold_capture_and_release_remainder(self) -> None:
        self.ledger.credit("AGN-1", "AED", Decimal("1000.00"), "topup-1")
        hold, hold_entry = self.ledger.hold(
            "AGN-1", "AED", Decimal("400.00"), "hold-1", reference_id="BKG-1"
        )
        self.assertEqual(hold.status, "HELD")
        self.assertEqual(hold_entry.balance_after, Decimal("600.00"))
        self.assertEqual(hold_entry.escrow_after, Decimal("400.00"))

        # Partial capture with remainder released back to available
        cap_entry = self.ledger.capture(
            hold.hold_id, "cap-1", amount=Decimal("350.00"), release_remainder=True
        )
        self.assertEqual(cap_entry.balance_after, Decimal("650.00"))
        self.assertEqual(cap_entry.escrow_after, Decimal("0.00"))
        updated_hold = self.ledger.get_hold(hold.hold_id)
        self.assertEqual(updated_hold.status, "CAPTURED")
        self.assertEqual(updated_hold.captured, Decimal("350.00"))
        self.assertEqual(updated_hold.released, Decimal("50.00"))

        with self.assertRaises(InvalidHoldStateError):
            self.ledger.capture(hold.hold_id, "cap-2", amount=Decimal("10.00"))

    def test_release_hold_returns_funds_to_available(self) -> None:
        self.ledger.credit("AGN-1", "EUR", Decimal("800.00"), "topup-1")
        hold, _ = self.ledger.hold("AGN-1", "EUR", Decimal("300.00"), "hold-1")
        rel = self.ledger.release_hold(hold.hold_id, "rel-1")
        self.assertEqual(rel.balance_after, Decimal("800.00"))
        self.assertEqual(rel.escrow_after, Decimal("0.00"))
        self.assertEqual(self.ledger.get_hold(hold.hold_id).status, "RELEASED")

    def test_refund_credits_available_and_records_statement(self) -> None:
        self.ledger.credit("AGN-1", "USD", Decimal("1000.00"), "topup-1")
        hold, _ = self.ledger.hold("AGN-1", "USD", Decimal("500.00"), "hold-1")
        self.ledger.capture(hold.hold_id, "cap-1")
        ref_entry = self.ledger.refund(
            "AGN-1", "USD", Decimal("450.00"), "ref-1", reference_id="BKG-1"
        )
        self.assertEqual(ref_entry.entry_type, "REFUND")
        self.assertEqual(ref_entry.balance_after, Decimal("950.00"))

        statement = self.ledger.get_statement("AGN-1", "USD")
        self.assertEqual([e.entry_type for e in statement], ["CREDIT", "HOLD", "CAPTURE", "REFUND"])

    def test_validation_and_persistence(self) -> None:
        with self.assertRaises(WalletNotFoundError):
            self.ledger.get_balance("MISSING", "AED")
        with self.assertRaises(LedgerError):
            self.ledger.credit("AGN-1", "AED", Decimal("0.00"), "zero-1")

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ledger.sqlite3"
            l1 = Ledger(db_path)
            l1.credit("AGN-PERSIST", "JPY", Decimal("50000"), "jpy-1")
            l1.close()

            l2 = Ledger(db_path)
            bal = l2.get_balance("AGN-PERSIST", "JPY")
            self.assertEqual(bal.available, Decimal("50000"))
            l2.close()


if __name__ == "__main__":
    unittest.main()
