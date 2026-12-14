"""Unit tests for B2B booking state machine, KYC gating, and invoicing."""

from __future__ import annotations

import json
import unittest
from decimal import Decimal

from src.booking import (
    BookingEngine,
    BookingState,
    CreditLimitExceededError,
    InvalidBookingTransitionError,
    KycStatus,
    KycVerificationError,
    PartnerProfile,
    PartnerRegistry,
    PaymentMode,
)
from src.ledger import Ledger
from src.suppliers import MarkupRule, NormalizedOffer, RateNormalizer


def _sample_offer(
    *,
    net: str = "1000.00",
    cancel_policy: str = "Free cancellation until 2026-12-20",
) -> NormalizedOffer:
    norm = RateNormalizer(
        rules=[MarkupRule(markup_pct=Decimal("10.0"), commission_pct=Decimal("5.0"))]
    )
    return norm.normalize(
        {
            "supplier_id": "SUP-TEST",
            "offer_id": "OFF-TEST-1",
            "product_type": "HOTEL",
            "property_name": "Jumeirah Beach Hotel",
            "city": "Dubai",
            "currency": "AED",
            "net_rate": net,
            "cancellation_policy": cancel_policy,
            "rating": 5.0,
        }
    )


class TestBookingEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.ledger = Ledger(":memory:")
        self.partners = PartnerRegistry()
        self.engine = BookingEngine(ledger=self.ledger, partners=self.partners)

        self.partners.register(
            PartnerProfile(
                agency_id="AGN-VERIFIED",
                legal_name="Gulf Star Travels LLC",
                country="AE",
                kyc_status=KycStatus.VERIFIED,
                payment_mode=PaymentMode.PREPAID,
                tax_id="TRN-100001",
            )
        )
        self.ledger.credit("AGN-VERIFIED", "AED", Decimal("5000.00"), "seed-1")

    def tearDown(self) -> None:
        self.ledger.close()

    def test_full_prepaid_lifecycle_and_invoice_outputs(self) -> None:
        offer = _sample_offer(net="1000.00")
        # 10% markup => 1100.00 sell; 5% comm => 55.00; net cost = 1045.00
        self.assertEqual(offer.agency_net_cost, Decimal("1045.00"))

        bkg = self.engine.create_draft(
            "AGN-VERIFIED", offer, "Amina Ali", "2026-12-22", "2026-12-24"
        )
        self.assertEqual(bkg.state, BookingState.DRAFT)

        bkg = self.engine.hold_booking(bkg.booking_id, "h-1")
        self.assertEqual(bkg.state, BookingState.HELD)
        bal_held = self.ledger.get_balance("AGN-VERIFIED", "AED")
        self.assertEqual(bal_held.available, Decimal("3955.00"))
        self.assertEqual(bal_held.escrow, Decimal("1045.00"))

        bkg = self.engine.confirm_booking(bkg.booking_id, "SUP-REF-77", "c-1")
        self.assertEqual(bkg.state, BookingState.CONFIRMED)
        bal_conf = self.ledger.get_balance("AGN-VERIFIED", "AED")
        self.assertEqual(bal_conf.escrow, Decimal("0.00"))

        inv = self.engine.generate_invoice(bkg.booking_id, invoice_number="INV-DXB-001")
        self.assertEqual(bkg.state, BookingState.INVOICED)
        # 5% UAE VAT on 1045.00 = 52.25 => total 1097.25
        self.assertEqual(inv.tax_amount, Decimal("52.25"))
        self.assertEqual(inv.total_amount, Decimal("1097.25"))

        parsed = json.loads(inv.to_json())
        self.assertEqual(parsed["invoice_number"], "INV-DXB-001")
        self.assertEqual(parsed["financials"]["total_amount"], "1097.25")
        self.assertIn("Gulf Star Travels LLC", inv.to_markdown())

    def test_invalid_transitions_rejected(self) -> None:
        offer = _sample_offer()
        bkg = self.engine.create_draft(
            "AGN-VERIFIED", offer, "Guest", "2026-12-22", "2026-12-24"
        )
        with self.assertRaises(InvalidBookingTransitionError):
            self.engine.confirm_booking(bkg.booking_id, "REF-1", "c-1")

        self.engine.cancel_booking(bkg.booking_id, "No longer needed", "can-1")
        with self.assertRaises(InvalidBookingTransitionError):
            self.engine.hold_booking(bkg.booking_id, "h-1")

    def test_kyc_gating_and_credit_line_limits(self) -> None:
        self.partners.register(
            PartnerProfile(
                agency_id="AGN-CREDIT",
                legal_name="Horizon Credit Tours",
                country="GB",
                kyc_status=KycStatus.PENDING,
                payment_mode=PaymentMode.CREDIT_LINE,
                credit_limit=Decimal("1500.00"),
            )
        )
        offer = _sample_offer(net="1000.00")  # net_cost = 1045.00
        bkg1 = self.engine.create_draft(
            "AGN-CREDIT", offer, "John Smith", "2026-12-22", "2026-12-23"
        )
        with self.assertRaises(KycVerificationError):
            self.engine.hold_booking(bkg1.booking_id, "h-cred-1")

        # Verify KYC and retry -> succeeds
        self.partners.verify_kyc("AGN-CREDIT")
        self.engine.hold_booking(bkg1.booking_id, "h-cred-1")
        self.assertEqual(self.engine.get_credit_exposure("AGN-CREDIT"), Decimal("1045.00"))

        # Second booking exceeds 1500.00 credit limit
        bkg2 = self.engine.create_draft(
            "AGN-CREDIT", offer, "Jane Smith", "2026-12-22", "2026-12-23"
        )
        with self.assertRaises(CreditLimitExceededError):
            self.engine.hold_booking(bkg2.booking_id, "h-cred-2")

    def test_cancellation_from_held_and_invoiced_with_penalty(self) -> None:
        # 1. Cancel from HELD -> full escrow release
        free_offer = _sample_offer(net="1000.00")
        b_held = self.engine.create_draft(
            "AGN-VERIFIED", free_offer, "Guest A", "2026-12-22", "2026-12-23"
        )
        self.engine.hold_booking(b_held.booking_id, "hold-a")
        self.engine.cancel_booking(b_held.booking_id, "Client changed dates", "can-a")
        self.assertEqual(b_held.state, BookingState.CANCELLED)
        self.assertEqual(b_held.penalty_amount, Decimal("0.00"))
        self.assertEqual(
            self.ledger.get_balance("AGN-VERIFIED", "AED").available, Decimal("5000.00")
        )

        # 2. Cancel from INVOICED with 20% penalty -> 80% refunded
        partial_offer = _sample_offer(
            net="1000.00", cancel_policy="20% penalty after 2026-12-15"
        )
        b_inv = self.engine.create_draft(
            "AGN-VERIFIED", partial_offer, "Guest B", "2026-12-22", "2026-12-23"
        )
        self.engine.hold_booking(b_inv.booking_id, "hold-b")
        self.engine.confirm_booking(b_inv.booking_id, "REF-B", "conf-b")
        self.engine.generate_invoice(b_inv.booking_id)
        self.engine.cancel_booking(b_inv.booking_id, "Flight cancelled", "can-b")

        # 20% of 1045.00 = 209.00 penalty; 836.00 refunded
        self.assertEqual(b_inv.penalty_amount, Decimal("209.00"))
        self.assertEqual(b_inv.refund_amount, Decimal("836.00"))
        # 5000 - 1045 + 836 = 4791.00
        self.assertEqual(
            self.ledger.get_balance("AGN-VERIFIED", "AED").available, Decimal("4791.00")
        )


if __name__ == "__main__":
    unittest.main()
