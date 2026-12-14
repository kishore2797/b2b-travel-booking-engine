"""Unit tests for multi-supplier rate normalization, cancellation parsing, and ranking."""

from __future__ import annotations

import unittest
from decimal import Decimal

from src.suppliers import (
    CancellationPolicyParser,
    CancellationType,
    MarkupRule,
    OfferRanker,
    RankingStrategy,
    RateNormalizer,
    SupplierError,
)


class TestSuppliers(unittest.TestCase):
    def test_cancellation_policy_parser(self) -> None:
        free = CancellationPolicyParser.parse(
            "Free cancellation until 2026-12-20T23:59:00Z"
        )
        self.assertEqual(free.policy_type, CancellationType.FREE_CANCELLATION)
        self.assertTrue(free.refundable)
        self.assertEqual(free.free_until, "2026-12-20T23:59:00Z")
        self.assertEqual(free.calculate_penalty(Decimal("1000.00")), Decimal("0.00"))

        partial = CancellationPolicyParser.parse("25% penalty after 2026-12-18")
        self.assertEqual(partial.policy_type, CancellationType.PARTIAL_REFUND)
        self.assertTrue(partial.refundable)
        self.assertEqual(partial.calculate_penalty(Decimal("1000.00")), Decimal("250.00"))

        nrf = CancellationPolicyParser.parse("Non-refundable (NRF)")
        self.assertEqual(nrf.policy_type, CancellationType.NON_REFUNDABLE)
        self.assertFalse(nrf.refundable)
        self.assertEqual(nrf.calculate_penalty(Decimal("1000.00")), Decimal("1000.00"))

    def test_markup_specificity_and_commission_calculation(self) -> None:
        normalizer = RateNormalizer(
            rules=[
                MarkupRule(markup_pct=Decimal("10.0"), commission_pct=Decimal("2.0")),
                MarkupRule(
                    supplier_id="SUP-A",
                    city="Dubai",
                    agency_tier="GOLD",
                    markup_pct=Decimal("5.0"),
                    commission_pct=Decimal("4.0"),
                    flat_fee=Decimal("10.00"),
                ),
            ]
        )
        offer = normalizer.normalize(
            {
                "supplier_id": "SUP-A",
                "offer_id": "OFF-1",
                "product_type": "HOTEL",
                "property_name": "Dubai Marina Hotel",
                "city": "Dubai",
                "currency": "AED",
                "net_price": "1000.00",
                "cancel_policy": "Free cancellation until 2026-12-20",
            },
            agency_tier="GOLD",
        )
        # 5% of 1000 + 10 = 60 markup => sell_rate 1060.00
        # 4% of 1060 = 42.40 commission => agency_net_cost 1017.60
        self.assertEqual(offer.markup_amount, Decimal("60.00"))
        self.assertEqual(offer.sell_rate, Decimal("1060.00"))
        self.assertEqual(offer.commission_amount, Decimal("42.40"))
        self.assertEqual(offer.agency_net_cost, Decimal("1017.60"))

    def test_fx_normalization_and_missing_fields(self) -> None:
        normalizer = RateNormalizer()
        offer = normalizer.normalize(
            {
                "supplier": "SUP-TRANSFER",
                "quote_id": "TR-100",
                "type": "TRANSFER",
                "route": "DXB Airport -> Downtown Dubai VIP SUV",
                "ccy": "USD",
                "base_fare": "100.00",
                "cancellation": "Free cancellation until 2026-12-21",
            },
            target_currency="AED",
        )
        self.assertEqual(offer.currency, "AED")
        self.assertGreater(offer.net_rate, Decimal("360.00"))

        with self.assertRaises(SupplierError):
            normalizer.normalize({"supplier_id": "SUP-X"})

    def test_offer_ranker_strategies_and_determinism(self) -> None:
        normalizer = RateNormalizer(
            rules=[MarkupRule(markup_pct=Decimal("0.0"), commission_pct=Decimal("0.0"))]
        )
        offers = normalizer.normalize_many(
            [
                {
                    "supplier_id": "SUP-B",
                    "offer_id": "O-NRF",
                    "title": "Hotel X",
                    "currency": "AED",
                    "net_rate": "950.00",
                    "cancellation_policy": "Non-refundable",
                    "rating": 4.0,
                },
                {
                    "supplier_id": "SUP-A",
                    "offer_id": "O-FLEX",
                    "title": "Hotel X",
                    "currency": "AED",
                    "net_rate": "980.00",
                    "cancellation_policy": "Free cancellation until 2026-12-20",
                    "rating": 5.0,
                },
            ]
        )
        lowest = OfferRanker.rank(offers, RankingStrategy.LOWEST_PRICE)
        self.assertEqual(lowest[0].offer_id, "O-NRF")

        flex = OfferRanker.rank(offers, RankingStrategy.FLEXIBLE_FIRST)
        self.assertEqual(flex[0].offer_id, "O-FLEX")

        best = OfferRanker.rank(offers, RankingStrategy.BEST_VALUE)
        self.assertEqual(best[0].offer_id, "O-FLEX")


if __name__ == "__main__":
    unittest.main()
