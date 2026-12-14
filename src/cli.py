"""Runnable CLI for the B2B Travel Booking Engine."""

from __future__ import annotations

import argparse
import sys
from decimal import Decimal
from typing import Sequence

from src.booking import (
    BookingEngine,
    KycStatus,
    KycVerificationError,
    PartnerProfile,
    PartnerRegistry,
    PaymentMode,
)
from src.ledger import Ledger
from src.suppliers import MarkupRule, OfferRanker, RankingStrategy, RateNormalizer


def run_demo() -> int:
    """Simulate an end-to-end Dubai/global B2B agency booking workflow."""
    print("=== B2B Travel Booking Engine — Dubai / Global Agency Demo ===\n")

    ledger = Ledger(":memory:")
    partners = PartnerRegistry()
    engine = BookingEngine(ledger=ledger, partners=partners)

    # 1. Partner registration & KYC gating
    partners.register(
        PartnerProfile(
            agency_id="AGN-DXB-001",
            legal_name="Arabian Horizon Travels LLC",
            country="AE",
            kyc_status=KycStatus.VERIFIED,
            payment_mode=PaymentMode.PREPAID,
            agency_tier="GOLD",
            tax_id="TRN-100492817200003",
        )
    )
    partners.register(
        PartnerProfile(
            agency_id="AGN-NEW-999",
            legal_name="Unverified Sandbox Tours",
            country="AE",
            kyc_status=KycStatus.PENDING,
            payment_mode=PaymentMode.CREDIT_LINE,
            credit_limit=Decimal("25000.00"),
        )
    )

    # Fund verified agency AED wallet
    ledger.credit(
        agency_id="AGN-DXB-001",
        currency="AED",
        amount=Decimal("20000.00"),
        idempotency_key="demo-topup-001",
        reference_id="WIRE-DXB-202612",
    )
    bal = ledger.get_balance("AGN-DXB-001", "AED")
    print(f"[1] Funded AGN-DXB-001 Wallet: Available={bal.currency} {bal.available:.2f}")

    # 2. Multi-supplier quote normalization & ranking (Dubai Downtown Hotel)
    raw_quotes = [
        {
            "supplier_id": "SUP-HOTELBEDS",
            "offer_id": "HB-DXB-901",
            "product_type": "HOTEL",
            "property_name": "Address Downtown Dubai (5*)",
            "city": "Dubai",
            "ccy": "USD",
            "net_price": "1150.00",
            "cancel_policy": "Non-refundable",
            "meal_plan": "BED_AND_BREAKFAST",
            "stars": 5.0,
        },
        {
            "supplier_id": "SUP-RATEHAWK",
            "offer_id": "RH-DXB-442",
            "product_type": "HOTEL",
            "title": "Address Downtown Dubai (5*)",
            "city": "Dubai",
            "currency_code": "AED",
            "amount_net": "4100.00",
            "cancellation": "Free cancellation until 2026-12-20T23:59:00Z",
            "board_basis": "BED_AND_BREAKFAST",
            "rating": 5.0,
        },
        {
            "supplier_id": "SUP-DIRECT-AE",
            "offer_id": "DR-DXB-108",
            "product_type": "HOTEL",
            "hotel_name": "Palace Downtown Dubai (5*)",
            "city": "Dubai",
            "currency": "AED",
            "net_rate": "4350.00",
            "cancellation_policy": "25% penalty after 2026-12-18",
            "board_basis": "HALF_BOARD",
            "stars": 5.0,
        },
    ]

    normalizer = RateNormalizer(
        rules=[
            MarkupRule(
                supplier_id="*",
                product_type="HOTEL",
                city="Dubai",
                agency_tier="GOLD",
                markup_pct=Decimal("7.5"),
                commission_pct=Decimal("4.0"),
            )
        ]
    )
    offers = normalizer.normalize_many(
        raw_quotes, agency_tier="GOLD", target_currency="AED"
    )
    ranked = OfferRanker.rank(offers, strategy=RankingStrategy.BEST_VALUE)

    print("\n[2] Multi-Supplier Normalized & Ranked Offers (Target: AED):")
    for idx, offer in enumerate(ranked, start=1):
        print(
            f"  #{idx} {offer.offer_id} ({offer.supplier_id}) | {offer.title} | "
            f"Net={offer.currency} {offer.agency_net_cost:.2f} | "
            f"Policy={offer.cancellation_policy.policy_type.value}"
        )

    best_offer = ranked[0]

    # 3. Demonstrate KYC gating blocking unverified partner
    print("\n[3] Testing KYC Gating on Unverified Partner (AGN-NEW-999):")
    blocked_draft = engine.create_draft(
        agency_id="AGN-NEW-999",
        offer=best_offer,
        guest_name="Tariq Al Mansoor",
        check_in="2026-12-22",
        check_out="2026-12-25",
    )
    try:
        engine.hold_booking(blocked_draft.booking_id, idempotency_key="demo-blocked-1")
    except KycVerificationError as exc:
        print(f"  Blocked as expected: {exc}")

    # 4. Execute verified agency booking lifecycle: DRAFT -> HELD -> CONFIRMED -> INVOICED
    print("\n[4] Executing Verified B2B Booking Lifecycle (AGN-DXB-001):")
    booking = engine.create_draft(
        agency_id="AGN-DXB-001",
        offer=best_offer,
        guest_name="Layla Hassan",
        check_in="2026-12-22",
        check_out="2026-12-25",
        passengers=2,
    )
    print(f"  Created {booking.booking_id} [{booking.state.value}]")

    booking = engine.hold_booking(booking.booking_id, idempotency_key="demo-hold-001")
    # Demonstrate idempotent replay protection on ledger hold
    _, replay_entry = ledger.hold(
        agency_id="AGN-DXB-001",
        currency=booking.currency,
        amount=booking.amount,
        idempotency_key="demo-hold-001:hold",
        reference_id=booking.booking_id,
    )
    mid_bal = ledger.get_balance("AGN-DXB-001", "AED")
    print(
        f"  Held {booking.booking_id} [{booking.state.value}] | "
        f"Idempotent Replay={replay_entry.idempotent_replay} | "
        f"Available={mid_bal.available:.2f}, Escrow={mid_bal.escrow:.2f}"
    )

    booking = engine.confirm_booking(
        booking.booking_id,
        supplier_confirmation_ref="RH-CONF-884120",
        idempotency_key="demo-confirm-001",
    )
    print(
        f"  Confirmed {booking.booking_id} [{booking.state.value}] | "
        f"Supplier Ref={booking.supplier_confirmation_ref}"
    )

    invoice = engine.generate_invoice(booking.booking_id)
    print(f"  Invoiced {booking.booking_id} [{booking.state.value}] -> {invoice.invoice_number}\n")

    print(invoice.to_markdown())

    final_bal = ledger.get_balance("AGN-DXB-001", "AED")
    print(
        f"\n[5] Final Wallet Balance (AGN-DXB-001): "
        f"Available={final_bal.currency} {final_bal.available:.2f}, "
        f"Escrow={final_bal.currency} {final_bal.escrow:.2f}"
    )
    ledger.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="b2b-travel-booking-engine",
        description="B2B Travel Booking Engine CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("demo", help="Run end-to-end Dubai/global B2B agency booking demo")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "demo":
        return run_demo()
    return 1


if __name__ == "__main__":
    sys.exit(main())
