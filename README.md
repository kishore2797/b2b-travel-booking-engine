# b2b-travel-booking-engine

[![CI](https://github.com/kishore2797/b2b-travel-booking-engine/actions/workflows/ci.yml/badge.svg)](https://github.com/kishore2797/b2b-travel-booking-engine/actions/workflows/ci.yml)

Zero-dependency Python 3 B2B travel booking engine featuring multi-supplier rate aggregation, deterministic markup/commission rules, a strict booking & KYC state machine, an ACID SQLite multi-currency wallet/escrow ledger, and structured JSON/Markdown tax invoicing.

## Architecture

```mermaid
flowchart LR
    S["Multi-Supplier Quotes<br/>(HotelBeds / RateHawk / Direct)"] --> N["RateNormalizer &<br/>CancellationPolicyParser"]
    N --> R["OfferRanker<br/>(BEST_VALUE / LOWEST_PRICE / FLEXIBLE_FIRST)"]
    R --> B["BookingEngine<br/>(DRAFT -> HELD -> CONFIRMED -> INVOICED -> CANCELLED)"]
    K["PartnerRegistry<br/>(KYC Status & Credit Limit)"] --> B
    B <--> L["SQLite ACID Ledger<br/>(Credit / Debit / Hold / Capture / Refund + Idempotency)"]
    B --> I["Invoice Generator<br/>(JSON & Markdown + VAT)"]
```

## Quickstart

Requires **Python 3.11+** (zero third-party runtime dependencies).

```bash
# Run the end-to-end Dubai / global B2B agency workflow demo
python3 -m src.cli demo

# Run the full unit test suite
python3 -m unittest discover -s tests -v
```

## Modules

- **`src/ledger.py`** — SQLite-backed ACID multi-currency B2B agency wallet & escrow ledger (`Ledger`). Enforces `CHECK (available_minor >= 0)` and `CHECK (escrow_minor >= 0)`, `BEGIN IMMEDIATE` write serialization, and idempotency-key replay/conflict protection across `credit`, `debit`, `hold`, `capture`, `release_hold`, and `refund`.
- **`src/suppliers.py`** — Heterogeneous supplier quote normalizer (`RateNormalizer`), cancellation policy parser (`CancellationPolicyParser`), deterministic specificity-ranked markup & agency commission rules (`MarkupRule`), FX conversion, and deterministic offer ranking (`OfferRanker`).
- **`src/booking.py`** — B2B booking lifecycle state machine (`BookingEngine`: `DRAFT -> HELD -> CONFIRMED -> INVOICED -> CANCELLED`), partner KYC gating (`PartnerRegistry`, `KycStatus.VERIFIED` enforcement before holds/credit-line bookings), credit-limit exposure checks, cancellation penalty/refund orchestration, and structured `Invoice` export (`.to_json()` and `.to_markdown()`).
- **`src/cli.py`** — Runnable CLI (`python3 -m src.cli demo`) simulating partner KYC gating, multi-supplier AED/USD quote normalization, idempotent escrow hold/capture, and UAE VAT invoice generation.

## API Example

```python
from decimal import Decimal
from src.booking import BookingEngine, KycStatus, PartnerProfile, PartnerRegistry, PaymentMode
from src.ledger import Ledger
from src.suppliers import MarkupRule, OfferRanker, RateNormalizer

ledger = Ledger(":memory:")
partners = PartnerRegistry()
partners.register(
    PartnerProfile(
        agency_id="AGN-DXB-001",
        legal_name="Arabian Horizon Travels LLC",
        country="AE",
        kyc_status=KycStatus.VERIFIED,
        payment_mode=PaymentMode.PREPAID,
        tax_id="TRN-100492817200003",
    )
)
ledger.credit("AGN-DXB-001", "AED", Decimal("10000.00"), "topup-1")

normalizer = RateNormalizer(rules=[MarkupRule(markup_pct=Decimal("8.0"), commission_pct=Decimal("3.0"))])
offers = normalizer.normalize_many(
    [
        {
            "supplier_id": "SUP-RATEHAWK",
            "offer_id": "RH-1",
            "title": "Address Downtown Dubai",
            "currency": "AED",
            "net_rate": "2000.00",
            "cancellation_policy": "Free cancellation until 2026-12-20",
        }
    ]
)
best = OfferRanker.rank(offers)[0]

engine = BookingEngine(ledger=ledger, partners=partners)
bkg = engine.create_draft("AGN-DXB-001", best, "Layla Hassan", "2026-12-22", "2026-12-24")
engine.hold_booking(bkg.booking_id, "hold-1")
engine.confirm_booking(bkg.booking_id, "SUP-CONF-001", "conf-1")
invoice = engine.generate_invoice(bkg.booking_id)
print(invoice.to_markdown())
```

## License

MIT — Copyright (c) 2026 Kishore K. See [LICENSE](LICENSE).
