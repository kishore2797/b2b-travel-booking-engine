"""Multi-supplier hotel & transfer rate normalizer, cancellation parser, and offer ranker."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from enum import Enum
from typing import Any


class SupplierError(Exception):
    """Base exception for supplier rate normalization and ranking."""


class CancellationType(str, Enum):
    FREE_CANCELLATION = "FREE_CANCELLATION"
    PARTIAL_REFUND = "PARTIAL_REFUND"
    NON_REFUNDABLE = "NON_REFUNDABLE"


class RankingStrategy(str, Enum):
    BEST_VALUE = "BEST_VALUE"
    LOWEST_PRICE = "LOWEST_PRICE"
    FLEXIBLE_FIRST = "FLEXIBLE_FIRST"


DEFAULT_FX_RATES_TO_USD: dict[str, Decimal] = {
    "USD": Decimal("1.0000"),
    "AED": Decimal("0.272294"),
    "EUR": Decimal("1.0850"),
    "GBP": Decimal("1.2700"),
    "SAR": Decimal("0.266667"),
    "INR": Decimal("0.011905"),
    "SGD": Decimal("0.7450"),
}


def _q2(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class CancellationPolicy:
    """Normalized cancellation policy extracted from supplier payloads."""

    policy_type: CancellationType
    refundable: bool
    penalty_percent: Decimal
    penalty_flat: Decimal = Decimal("0.00")
    free_until: str | None = None
    raw_text: str = ""

    def calculate_penalty(self, total_amount: Decimal) -> Decimal:
        """Compute deterministic cancellation fee for a given booking total."""
        if self.policy_type == CancellationType.FREE_CANCELLATION:
            return Decimal("0.00")
        pct_fee = _q2(total_amount * (self.penalty_percent / Decimal("100")))
        fee = pct_fee + self.penalty_flat
        return min(total_amount, fee)


class CancellationPolicyParser:
    """Parses heterogeneous supplier cancellation strings or dicts."""

    _PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")
    _DATE_RE = re.compile(
        r"(\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?Z?)?)"
    )

    @classmethod
    def parse(cls, raw: str | dict[str, Any] | CancellationPolicy) -> CancellationPolicy:
        if isinstance(raw, CancellationPolicy):
            return raw

        if isinstance(raw, dict):
            raw_type = str(raw.get("type", "")).strip().upper()
            free_until = raw.get("free_until")
            pct = Decimal(str(raw.get("penalty_percent", "0")))
            flat = Decimal(str(raw.get("penalty_flat", "0")))
            raw_text = str(raw.get("raw_text", raw))
            if raw_type in ("NON_REFUNDABLE", "NRF") or pct >= Decimal("100"):
                return CancellationPolicy(
                    policy_type=CancellationType.NON_REFUNDABLE,
                    refundable=False,
                    penalty_percent=Decimal("100"),
                    penalty_flat=Decimal("0.00"),
                    free_until=None,
                    raw_text=raw_text,
                )
            if raw_type == "FREE_CANCELLATION" or (pct == 0 and flat == 0):
                return CancellationPolicy(
                    policy_type=CancellationType.FREE_CANCELLATION,
                    refundable=True,
                    penalty_percent=Decimal("0"),
                    penalty_flat=Decimal("0.00"),
                    free_until=str(free_until) if free_until else None,
                    raw_text=raw_text,
                )
            return CancellationPolicy(
                policy_type=CancellationType.PARTIAL_REFUND,
                refundable=True,
                penalty_percent=pct,
                penalty_flat=_q2(flat),
                free_until=str(free_until) if free_until else None,
                raw_text=raw_text,
            )

        text = str(raw).strip()
        lower = text.lower()
        date_match = cls._DATE_RE.search(text)
        free_until = date_match.group(1) if date_match else None

        if any(tok in lower for tok in ("non-refundable", "non refundable", "nrf", "no refund")):
            return CancellationPolicy(
                policy_type=CancellationType.NON_REFUNDABLE,
                refundable=False,
                penalty_percent=Decimal("100"),
                raw_text=text,
            )

        pct_match = cls._PCT_RE.search(text)
        if pct_match:
            pct = Decimal(pct_match.group(1))
            if pct >= Decimal("100"):
                return CancellationPolicy(
                    policy_type=CancellationType.NON_REFUNDABLE,
                    refundable=False,
                    penalty_percent=Decimal("100"),
                    raw_text=text,
                )
            if pct == Decimal("0"):
                return CancellationPolicy(
                    policy_type=CancellationType.FREE_CANCELLATION,
                    refundable=True,
                    penalty_percent=Decimal("0"),
                    free_until=free_until,
                    raw_text=text,
                )
            return CancellationPolicy(
                policy_type=CancellationType.PARTIAL_REFUND,
                refundable=True,
                penalty_percent=pct,
                free_until=free_until,
                raw_text=text,
            )

        if "free" in lower:
            return CancellationPolicy(
                policy_type=CancellationType.FREE_CANCELLATION,
                refundable=True,
                penalty_percent=Decimal("0"),
                free_until=free_until,
                raw_text=text,
            )

        # Conservative default for ambiguous policies
        return CancellationPolicy(
            policy_type=CancellationType.NON_REFUNDABLE,
            refundable=False,
            penalty_percent=Decimal("100"),
            raw_text=text,
        )


@dataclass(frozen=True)
class MarkupRule:
    """Deterministic B2B markup and agency commission rule."""

    supplier_id: str = "*"
    product_type: str = "*"
    city: str = "*"
    agency_tier: str = "*"
    markup_pct: Decimal = Decimal("8.0")
    commission_pct: Decimal = Decimal("3.0")
    flat_fee: Decimal = Decimal("0.00")

    def specificity(self) -> tuple[int, int, int, int]:
        return (
            1 if self.supplier_id != "*" else 0,
            1 if self.product_type != "*" else 0,
            1 if self.city != "*" else 0,
            1 if self.agency_tier != "*" else 0,
        )

    def matches(
        self,
        *,
        supplier_id: str,
        product_type: str,
        city: str,
        agency_tier: str,
    ) -> bool:
        return (
            self.supplier_id in ("*", supplier_id)
            and self.product_type in ("*", product_type)
            and self.city.lower() in ("*", city.lower())
            and self.agency_tier.lower() in ("*", agency_tier.lower())
        )


@dataclass(frozen=True)
class NormalizedOffer:
    """Normalized B2B travel offer across heterogeneous suppliers."""

    offer_id: str
    supplier_id: str
    product_type: str
    title: str
    city: str
    currency: str
    net_rate: Decimal
    markup_amount: Decimal
    commission_amount: Decimal
    sell_rate: Decimal
    agency_net_cost: Decimal
    cancellation_policy: CancellationPolicy
    refundable: bool
    board_basis: str = "ROOM_ONLY"
    rating: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)


class RateNormalizer:
    """Normalizes heterogeneous supplier quotes and applies deterministic markup rules."""

    def __init__(
        self,
        rules: list[MarkupRule] | None = None,
        fx_rates_to_usd: dict[str, Decimal] | None = None,
    ) -> None:
        self._rules = list(rules) if rules is not None else [MarkupRule()]
        self._fx = dict(fx_rates_to_usd or DEFAULT_FX_RATES_TO_USD)

    def convert_currency(
        self, amount: Decimal, from_currency: str, to_currency: str
    ) -> Decimal:
        src = from_currency.strip().upper()
        dst = to_currency.strip().upper()
        if src == dst:
            return _q2(amount)
        if src not in self._fx or dst not in self._fx:
            raise SupplierError(f"Unsupported FX conversion pair: {src} -> {dst}")
        usd_amount = amount * self._fx[src]
        return _q2(usd_amount / self._fx[dst])

    def _select_rule(
        self,
        *,
        supplier_id: str,
        product_type: str,
        city: str,
        agency_tier: str,
    ) -> MarkupRule:
        matching = [
            r
            for r in self._rules
            if r.matches(
                supplier_id=supplier_id,
                product_type=product_type,
                city=city,
                agency_tier=agency_tier,
            )
        ]
        if not matching:
            return MarkupRule()
        matching.sort(key=lambda r: (sum(r.specificity()), r.specificity()), reverse=True)
        return matching[0]

    @staticmethod
    def _extract_first(payload: dict[str, Any], keys: tuple[str, ...], default: Any = None) -> Any:
        for key in keys:
            if key in payload and payload[key] is not None:
                return payload[key]
        return default

    def normalize(
        self,
        raw_quote: dict[str, Any],
        *,
        agency_tier: str = "STANDARD",
        target_currency: str | None = None,
    ) -> NormalizedOffer:
        supplier_id = str(
            self._extract_first(raw_quote, ("supplier_id", "supplier", "provider"), "")
        ).strip()
        if not supplier_id:
            raise SupplierError("Supplier quote missing supplier_id")

        offer_id = str(
            self._extract_first(raw_quote, ("offer_id", "quote_id", "rate_id", "id"), "")
        ).strip()
        if not offer_id:
            raise SupplierError("Supplier quote missing offer_id")

        product_type = str(
            self._extract_first(raw_quote, ("product_type", "type", "category"), "HOTEL")
        ).strip().upper()
        title = str(
            self._extract_first(
                raw_quote, ("title", "property_name", "hotel_name", "route", "name"), ""
            )
        ).strip()
        if not title:
            raise SupplierError(f"Supplier quote {offer_id!r} missing title/property_name")

        city = str(
            self._extract_first(raw_quote, ("city", "destination", "location"), "Dubai")
        ).strip()
        raw_ccy = str(
            self._extract_first(raw_quote, ("currency", "ccy", "currency_code"), "USD")
        ).strip().upper()

        raw_net = self._extract_first(
            raw_quote, ("net_rate", "net_price", "amount_net", "base_fare", "net")
        )
        if raw_net is None:
            raise SupplierError(f"Supplier quote {offer_id!r} missing net rate")
        net_rate = Decimal(str(raw_net))
        if net_rate <= 0:
            raise SupplierError(f"Supplier quote {offer_id!r} net rate must be positive")

        if target_currency:
            ccy = target_currency.strip().upper()
            net_rate = self.convert_currency(net_rate, raw_ccy, ccy)
        else:
            ccy = raw_ccy
            net_rate = _q2(net_rate)

        rule = self._select_rule(
            supplier_id=supplier_id,
            product_type=product_type,
            city=city,
            agency_tier=agency_tier,
        )
        markup_amount = _q2(net_rate * (rule.markup_pct / Decimal("100"))) + _q2(rule.flat_fee)
        sell_rate = _q2(net_rate + markup_amount)
        commission_amount = _q2(sell_rate * (rule.commission_pct / Decimal("100")))
        agency_net_cost = _q2(sell_rate - commission_amount)

        raw_cancel = self._extract_first(
            raw_quote,
            ("cancellation_policy", "cancel_policy", "cancellation", "policy"),
            "Non-refundable",
        )
        policy = CancellationPolicyParser.parse(raw_cancel)

        board_basis = str(
            self._extract_first(
                raw_quote, ("board_basis", "meal_plan", "vehicle_class"), "ROOM_ONLY"
            )
        ).strip().upper()
        rating = float(self._extract_first(raw_quote, ("rating", "stars", "score"), 0.0))

        return NormalizedOffer(
            offer_id=offer_id,
            supplier_id=supplier_id,
            product_type=product_type,
            title=title,
            city=city,
            currency=ccy,
            net_rate=net_rate,
            markup_amount=markup_amount,
            commission_amount=commission_amount,
            sell_rate=sell_rate,
            agency_net_cost=agency_net_cost,
            cancellation_policy=policy,
            refundable=policy.refundable,
            board_basis=board_basis,
            rating=rating,
            metadata=dict(raw_quote.get("metadata") or {}),
        )

    def normalize_many(
        self,
        raw_quotes: list[dict[str, Any]],
        *,
        agency_tier: str = "STANDARD",
        target_currency: str | None = None,
    ) -> list[NormalizedOffer]:
        return [
            self.normalize(q, agency_tier=agency_tier, target_currency=target_currency)
            for q in raw_quotes
        ]


class OfferRanker:
    """Deterministic best-offer ranker for normalized B2B travel quotes."""

    @staticmethod
    def _sort_key(
        offer: NormalizedOffer, strategy: RankingStrategy
    ) -> tuple[Any, ...]:
        if strategy == RankingStrategy.LOWEST_PRICE:
            return (
                offer.agency_net_cost,
                0 if offer.refundable else 1,
                offer.cancellation_policy.penalty_percent,
                -offer.rating,
                offer.supplier_id,
                offer.offer_id,
            )
        if strategy == RankingStrategy.FLEXIBLE_FIRST:
            flex_rank = {
                CancellationType.FREE_CANCELLATION: 0,
                CancellationType.PARTIAL_REFUND: 1,
                CancellationType.NON_REFUNDABLE: 2,
            }[offer.cancellation_policy.policy_type]
            return (
                flex_rank,
                offer.cancellation_policy.penalty_percent,
                offer.agency_net_cost,
                -offer.rating,
                offer.supplier_id,
                offer.offer_id,
            )
        # BEST_VALUE: composite score combining net cost, flexibility, and rating
        flex_penalty_factor = offer.cancellation_policy.penalty_percent * Decimal("0.25")
        rating_bonus = Decimal(str(offer.rating)) * Decimal("15")
        composite = offer.agency_net_cost + flex_penalty_factor - rating_bonus
        return (
            _q2(composite),
            0 if offer.refundable else 1,
            offer.agency_net_cost,
            offer.supplier_id,
            offer.offer_id,
        )

    @classmethod
    def rank(
        cls,
        offers: list[NormalizedOffer],
        strategy: RankingStrategy = RankingStrategy.BEST_VALUE,
    ) -> list[NormalizedOffer]:
        """Return offers sorted deterministically according to the chosen strategy."""
        return sorted(offers, key=lambda o: cls._sort_key(o, strategy))
