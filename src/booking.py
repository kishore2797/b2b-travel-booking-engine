"""B2B booking state machine, partner KYC gating, and structured invoice generator."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from enum import Enum
from typing import Any

from src.ledger import Ledger
from src.suppliers import NormalizedOffer


class BookingError(Exception):
    """Base exception for B2B booking lifecycle errors."""


class InvalidBookingTransitionError(BookingError):
    """Raised on illegal booking state machine transitions."""


class KycVerificationError(BookingError):
    """Raised when an agency fails KYC verification gating."""


class CreditLimitExceededError(BookingError):
    """Raised when a credit-line booking exceeds the partner's approved credit limit."""


class PartnerNotFoundError(BookingError):
    """Raised when an agency is not registered in PartnerRegistry."""


class BookingNotFoundError(BookingError):
    """Raised when a booking ID does not exist."""


class BookingState(str, Enum):
    DRAFT = "DRAFT"
    HELD = "HELD"
    CONFIRMED = "CONFIRMED"
    INVOICED = "INVOICED"
    CANCELLED = "CANCELLED"


class KycStatus(str, Enum):
    PENDING = "PENDING"
    VERIFIED = "VERIFIED"
    REJECTED = "REJECTED"
    SUSPENDED = "SUSPENDED"


class PaymentMode(str, Enum):
    PREPAID = "PREPAID"
    CREDIT_LINE = "CREDIT_LINE"


VALID_TRANSITIONS: dict[BookingState, set[BookingState]] = {
    BookingState.DRAFT: {BookingState.HELD, BookingState.CANCELLED},
    BookingState.HELD: {BookingState.CONFIRMED, BookingState.CANCELLED},
    BookingState.CONFIRMED: {BookingState.INVOICED, BookingState.CANCELLED},
    BookingState.INVOICED: {BookingState.CANCELLED},
    BookingState.CANCELLED: set(),
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _q2(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass
class PartnerProfile:
    """B2B travel agency partner profile with KYC and credit-line settings."""

    agency_id: str
    legal_name: str
    country: str
    kyc_status: KycStatus = KycStatus.PENDING
    payment_mode: PaymentMode = PaymentMode.PREPAID
    credit_limit: Decimal = Decimal("0.00")
    agency_tier: str = "STANDARD"
    tax_id: str = ""
    verified_at: str | None = None


class PartnerRegistry:
    """In-memory registry for B2B agency partners and their KYC status."""

    def __init__(self) -> None:
        self._partners: dict[str, PartnerProfile] = {}

    def register(self, profile: PartnerProfile) -> PartnerProfile:
        if not profile.agency_id.strip():
            raise BookingError("agency_id must not be empty")
        if profile.kyc_status == KycStatus.VERIFIED and not profile.verified_at:
            profile.verified_at = _utc_now_iso()
        self._partners[profile.agency_id] = profile
        return profile

    def get(self, agency_id: str) -> PartnerProfile:
        if agency_id not in self._partners:
            raise PartnerNotFoundError(f"Partner not registered: {agency_id!r}")
        return self._partners[agency_id]

    def verify_kyc(self, agency_id: str) -> PartnerProfile:
        partner = self.get(agency_id)
        partner.kyc_status = KycStatus.VERIFIED
        partner.verified_at = _utc_now_iso()
        return partner

    def reject_kyc(self, agency_id: str) -> PartnerProfile:
        partner = self.get(agency_id)
        partner.kyc_status = KycStatus.REJECTED
        return partner

    def suspend(self, agency_id: str) -> PartnerProfile:
        partner = self.get(agency_id)
        partner.kyc_status = KycStatus.SUSPENDED
        return partner


@dataclass(frozen=True)
class BookingEvent:
    """Audit event recorded on every booking state transition."""

    timestamp: str
    from_state: str | None
    to_state: str
    note: str


@dataclass
class Booking:
    """B2B travel booking aggregate."""

    booking_id: str
    agency_id: str
    offer: NormalizedOffer
    guest_name: str
    check_in: str
    check_out: str
    passengers: int
    payment_mode: PaymentMode
    currency: str
    amount: Decimal
    state: BookingState = BookingState.DRAFT
    hold_id: str | None = None
    supplier_confirmation_ref: str | None = None
    invoice_number: str | None = None
    cancellation_reason: str | None = None
    penalty_amount: Decimal = Decimal("0.00")
    refund_amount: Decimal = Decimal("0.00")
    created_at: str = field(default_factory=_utc_now_iso)
    updated_at: str = field(default_factory=_utc_now_iso)
    events: list[BookingEvent] = field(default_factory=list)


@dataclass(frozen=True)
class Invoice:
    """Structured B2B travel invoice supporting JSON and Markdown export."""

    invoice_number: str
    booking_id: str
    issued_at: str
    agency_id: str
    agency_legal_name: str
    agency_country: str
    agency_tax_id: str
    supplier_id: str
    supplier_confirmation_ref: str
    guest_name: str
    service_title: str
    product_type: str
    check_in: str
    check_out: str
    currency: str
    gross_sell_rate: Decimal
    agency_commission: Decimal
    net_amount: Decimal
    tax_rate_pct: Decimal
    tax_amount: Decimal
    total_amount: Decimal
    payment_mode: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "invoice_number": self.invoice_number,
            "booking_id": self.booking_id,
            "issued_at": self.issued_at,
            "agency": {
                "agency_id": self.agency_id,
                "legal_name": self.agency_legal_name,
                "country": self.agency_country,
                "tax_id": self.agency_tax_id,
            },
            "booking_details": {
                "supplier_id": self.supplier_id,
                "supplier_confirmation_ref": self.supplier_confirmation_ref,
                "guest_name": self.guest_name,
                "service_title": self.service_title,
                "product_type": self.product_type,
                "check_in": self.check_in,
                "check_out": self.check_out,
                "payment_mode": self.payment_mode,
            },
            "financials": {
                "currency": self.currency,
                "gross_sell_rate": f"{self.gross_sell_rate:.2f}",
                "agency_commission": f"{self.agency_commission:.2f}",
                "net_amount": f"{self.net_amount:.2f}",
                "tax_rate_pct": f"{self.tax_rate_pct:.2f}",
                "tax_amount": f"{self.tax_amount:.2f}",
                "total_amount": f"{self.total_amount:.2f}",
            },
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)

    def to_markdown(self) -> str:
        lines = [
            f"# B2B Tax Invoice: {self.invoice_number}",
            "",
            f"- **Issued At:** {self.issued_at}",
            f"- **Booking ID:** `{self.booking_id}`",
            f"- **Supplier Ref:** `{self.supplier_confirmation_ref}` ({self.supplier_id})",
            f"- **Payment Mode:** {self.payment_mode}",
            "",
            "## Partner Agency",
            f"- **Agency:** {self.agency_legal_name} (`{self.agency_id}`)",
            f"- **Country:** {self.agency_country}",
            f"- **Tax / TRN:** {self.agency_tax_id or 'N/A'}",
            "",
            "## Itinerary & Line Item",
            "| Guest | Service | Type | Check-In | Check-Out |",
            "|---|---|---|---|---|",
            f"| {self.guest_name} | {self.service_title} | {self.product_type} | {self.check_in} | {self.check_out} |",
            "",
            "## Financial Summary",
            f"- **Gross Sell Rate:** {self.currency} {self.gross_sell_rate:.2f}",
            f"- **Agency Commission:** -{self.currency} {self.agency_commission:.2f}",
            f"- **Net B2B Subtotal:** {self.currency} {self.net_amount:.2f}",
            f"- **VAT / Tax ({self.tax_rate_pct:.2f}%):** {self.currency} {self.tax_amount:.2f}",
            f"- **Total Payable:** **{self.currency} {self.total_amount:.2f}**",
        ]
        return "\n".join(lines)


class BookingEngine:
    """Orchestrates B2B booking lifecycle, KYC gating, ledger escrow, and invoicing."""

    def __init__(
        self,
        ledger: Ledger,
        partners: PartnerRegistry,
        *,
        require_kyc_for_all: bool = True,
    ) -> None:
        self._ledger = ledger
        self._partners = partners
        self._require_kyc_for_all = require_kyc_for_all
        self._bookings: dict[str, Booking] = {}
        self._invoices: dict[str, Invoice] = {}
        self._credit_exposure: dict[str, Decimal] = {}

    def get_booking(self, booking_id: str) -> Booking:
        if booking_id not in self._bookings:
            raise BookingNotFoundError(f"Booking not found: {booking_id!r}")
        return self._bookings[booking_id]

    def get_credit_exposure(self, agency_id: str) -> Decimal:
        return self._credit_exposure.get(agency_id, Decimal("0.00"))

    @staticmethod
    def _transition(booking: Booking, target: BookingState, note: str) -> None:
        allowed = VALID_TRANSITIONS[booking.state]
        if target not in allowed:
            raise InvalidBookingTransitionError(
                f"Cannot transition booking {booking.booking_id!r} "
                f"from {booking.state.value} to {target.value}"
            )
        prev = booking.state.value
        booking.state = target
        booking.updated_at = _utc_now_iso()
        booking.events.append(
            BookingEvent(
                timestamp=booking.updated_at,
                from_state=prev,
                to_state=target.value,
                note=note,
            )
        )

    def _assert_kyc_eligible(self, partner: PartnerProfile) -> None:
        if partner.payment_mode == PaymentMode.CREDIT_LINE or self._require_kyc_for_all:
            if partner.kyc_status != KycStatus.VERIFIED:
                raise KycVerificationError(
                    f"Agency {partner.agency_id!r} KYC status is {partner.kyc_status.value}; "
                    "VERIFIED KYC is required before holding or confirming bookings"
                )

    def create_draft(
        self,
        agency_id: str,
        offer: NormalizedOffer,
        guest_name: str,
        check_in: str,
        check_out: str,
        passengers: int = 1,
    ) -> Booking:
        """Create a new B2B booking in DRAFT state."""
        partner = self._partners.get(agency_id)
        if passengers < 1:
            raise BookingError("passengers must be >= 1")
        if not guest_name.strip():
            raise BookingError("guest_name must not be empty")

        booking_id = f"bkg_{uuid.uuid4().hex[:12]}"
        now = _utc_now_iso()
        booking = Booking(
            booking_id=booking_id,
            agency_id=agency_id,
            offer=offer,
            guest_name=guest_name.strip(),
            check_in=check_in,
            check_out=check_out,
            passengers=passengers,
            payment_mode=partner.payment_mode,
            currency=offer.currency,
            amount=offer.agency_net_cost,
            state=BookingState.DRAFT,
            created_at=now,
            updated_at=now,
            events=[
                BookingEvent(
                    timestamp=now,
                    from_state=None,
                    to_state=BookingState.DRAFT.value,
                    note=f"Draft created for {offer.title} ({offer.supplier_id})",
                )
            ],
        )
        self._bookings[booking_id] = booking
        return booking

    def hold_booking(self, booking_id: str, idempotency_key: str) -> Booking:
        """Transition DRAFT -> HELD after enforcing KYC and funds/credit checks."""
        booking = self.get_booking(booking_id)
        if booking.state != BookingState.DRAFT:
            raise InvalidBookingTransitionError(
                f"Cannot hold booking {booking_id!r} from state {booking.state.value}"
            )

        partner = self._partners.get(booking.agency_id)
        self._assert_kyc_eligible(partner)

        if partner.payment_mode == PaymentMode.CREDIT_LINE:
            current_exposure = self.get_credit_exposure(partner.agency_id)
            if current_exposure + booking.amount > partner.credit_limit:
                raise CreditLimitExceededError(
                    f"Credit limit exceeded for {partner.agency_id!r}: "
                    f"exposure={current_exposure}, requested={booking.amount}, "
                    f"limit={partner.credit_limit}"
                )
            self._credit_exposure[partner.agency_id] = _q2(
                current_exposure + booking.amount
            )
            self._transition(
                booking,
                BookingState.HELD,
                f"Credit-line hold placed ({booking.currency} {booking.amount})",
            )
            return booking

        hold_rec, _ = self._ledger.hold(
            agency_id=booking.agency_id,
            currency=booking.currency,
            amount=booking.amount,
            idempotency_key=f"{idempotency_key}:hold",
            reference_id=booking.booking_id,
            metadata={"offer_id": booking.offer.offer_id, "supplier": booking.offer.supplier_id},
        )
        booking.hold_id = hold_rec.hold_id
        self._transition(
            booking,
            BookingState.HELD,
            f"Escrow hold {hold_rec.hold_id} placed ({booking.currency} {booking.amount})",
        )
        return booking

    def confirm_booking(
        self,
        booking_id: str,
        supplier_confirmation_ref: str,
        idempotency_key: str,
    ) -> Booking:
        """Transition HELD -> CONFIRMED and capture escrowed funds."""
        booking = self.get_booking(booking_id)
        if booking.state != BookingState.HELD:
            raise InvalidBookingTransitionError(
                f"Cannot confirm booking {booking_id!r} from state {booking.state.value}"
            )
        if not supplier_confirmation_ref.strip():
            raise BookingError("supplier_confirmation_ref must not be empty")

        if booking.payment_mode == PaymentMode.PREPAID:
            if not booking.hold_id:
                raise BookingError(f"Prepaid booking {booking_id!r} missing hold_id")
            self._ledger.capture(
                hold_id=booking.hold_id,
                idempotency_key=f"{idempotency_key}:capture",
                metadata={"supplier_ref": supplier_confirmation_ref.strip()},
            )

        booking.supplier_confirmation_ref = supplier_confirmation_ref.strip()
        self._transition(
            booking,
            BookingState.CONFIRMED,
            f"Confirmed with supplier ref {booking.supplier_confirmation_ref}",
        )
        return booking

    def generate_invoice(
        self,
        booking_id: str,
        *,
        invoice_number: str | None = None,
        tax_rate_pct: Decimal | None = None,
    ) -> Invoice:
        """Transition CONFIRMED -> INVOICED and produce a structured B2B tax invoice."""
        booking = self.get_booking(booking_id)
        if booking.state != BookingState.CONFIRMED:
            raise InvalidBookingTransitionError(
                f"Cannot invoice booking {booking_id!r} from state {booking.state.value}"
            )

        partner = self._partners.get(booking.agency_id)
        if tax_rate_pct is None:
            rate = Decimal("5.00") if partner.country.upper() in ("AE", "UAE") else Decimal("0.00")
        else:
            rate = _q2(tax_rate_pct)

        net_amount = booking.amount
        tax_amount = _q2(net_amount * (rate / Decimal("100")))
        total_amount = _q2(net_amount + tax_amount)
        inv_no = invoice_number or f"INV-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{booking.booking_id[-6:].upper()}"

        invoice = Invoice(
            invoice_number=inv_no,
            booking_id=booking.booking_id,
            issued_at=_utc_now_iso(),
            agency_id=partner.agency_id,
            agency_legal_name=partner.legal_name,
            agency_country=partner.country,
            agency_tax_id=partner.tax_id,
            supplier_id=booking.offer.supplier_id,
            supplier_confirmation_ref=booking.supplier_confirmation_ref or "",
            guest_name=booking.guest_name,
            service_title=booking.offer.title,
            product_type=booking.offer.product_type,
            check_in=booking.check_in,
            check_out=booking.check_out,
            currency=booking.currency,
            gross_sell_rate=booking.offer.sell_rate,
            agency_commission=booking.offer.commission_amount,
            net_amount=net_amount,
            tax_rate_pct=rate,
            tax_amount=tax_amount,
            total_amount=total_amount,
            payment_mode=booking.payment_mode.value,
        )
        booking.invoice_number = inv_no
        self._invoices[inv_no] = invoice
        self._transition(booking, BookingState.INVOICED, f"Invoice {inv_no} issued")
        return invoice

    def cancel_booking(
        self,
        booking_id: str,
        reason: str,
        idempotency_key: str,
    ) -> Booking:
        """Cancel a booking and release escrow or refund net of cancellation penalty."""
        booking = self.get_booking(booking_id)
        if booking.state == BookingState.CANCELLED:
            raise InvalidBookingTransitionError(
                f"Booking {booking_id!r} is already CANCELLED"
            )

        prev_state = booking.state
        booking.cancellation_reason = reason.strip() or "Cancelled by agency"

        if prev_state == BookingState.DRAFT:
            booking.penalty_amount = Decimal("0.00")
            booking.refund_amount = Decimal("0.00")

        elif prev_state == BookingState.HELD:
            booking.penalty_amount = Decimal("0.00")
            booking.refund_amount = booking.amount
            if booking.payment_mode == PaymentMode.PREPAID and booking.hold_id:
                self._ledger.release_hold(
                    hold_id=booking.hold_id,
                    idempotency_key=f"{idempotency_key}:release",
                    metadata={"reason": booking.cancellation_reason},
                )
            elif booking.payment_mode == PaymentMode.CREDIT_LINE:
                exp = self.get_credit_exposure(booking.agency_id)
                self._credit_exposure[booking.agency_id] = max(
                    Decimal("0.00"), _q2(exp - booking.amount)
                )

        elif prev_state in (BookingState.CONFIRMED, BookingState.INVOICED):
            penalty = booking.offer.cancellation_policy.calculate_penalty(booking.amount)
            refund_amt = _q2(booking.amount - penalty)
            booking.penalty_amount = penalty
            booking.refund_amount = refund_amt
            if booking.payment_mode == PaymentMode.PREPAID and refund_amt > Decimal("0.00"):
                self._ledger.refund(
                    agency_id=booking.agency_id,
                    currency=booking.currency,
                    amount=refund_amt,
                    idempotency_key=f"{idempotency_key}:refund",
                    reference_id=booking.booking_id,
                    metadata={
                        "reason": booking.cancellation_reason,
                        "penalty": f"{penalty:.2f}",
                    },
                )
            elif booking.payment_mode == PaymentMode.CREDIT_LINE and refund_amt > Decimal("0.00"):
                exp = self.get_credit_exposure(booking.agency_id)
                self._credit_exposure[booking.agency_id] = max(
                    Decimal("0.00"), _q2(exp - refund_amt)
                )

        self._transition(
            booking,
            BookingState.CANCELLED,
            f"Cancelled ({booking.cancellation_reason}); penalty={booking.penalty_amount:.2f}, refund={booking.refund_amount:.2f}",
        )
        return booking
