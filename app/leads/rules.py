"""Rules in code: how a lead is scored and what offers a person may be asked to approve.

The model reports facts (volume, start date, intent); the score comes from these
rules, so it is explainable and the same facts always give the same score.
Offers are checked here before they reach Slack, and checked again when a
person clicks Approve, in case the price list changed in between.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.leads import catalog


@dataclass
class Score:
    level: str  # hot | warm | cold
    reasons: list[str]


def score_lead(kg_per_week: float | None, start_within_days: int | None, intent: str | None,
               business_type: str | None) -> Score:
    reasons: list[str] = []
    if intent == "just_browsing":
        return Score("cold", ["Says they are only looking for now"])
    if kg_per_week is None:
        reasons.append("Weekly volume not known yet")
        if intent == "ready_to_order" and business_type:
            return Score("warm", reasons + ["Ready to order"])
        return Score("cold", reasons)
    minimum = min(t["min_kg"] for p in catalog.catalog()["products"] for t in p["tiers"])
    if kg_per_week < minimum:
        return Score("cold", [f"About {kg_per_week:g} kg a week, under the {minimum:g} kg minimum"])
    reasons.append(f"About {kg_per_week:g} kg a week")
    soon = start_within_days is not None and start_within_days <= 30
    if kg_per_week >= 25:
        return Score("hot", reasons + ["25 kg a week or more"])
    if kg_per_week >= 10 and (soon or intent == "ready_to_order"):
        return Score("hot", reasons + (["Wants to start within 30 days"] if soon else ["Ready to order"]))
    if start_within_days is not None and not soon:
        reasons.append("Start date more than 30 days away")
    elif start_within_days is None:
        reasons.append("Start date not known yet")
    return Score("warm", reasons)


class OfferRejected(Exception):
    """The offer breaks a rule. The message says which, in words the model can act on."""


@dataclass
class Offer:
    product_id: str
    product_name: str
    kg_per_week: float
    list_price_per_kg: float
    offer_price_per_kg: float
    discount_pct: float

    @property
    def weekly_list(self) -> float:
        return round(self.list_price_per_kg * self.kg_per_week, 2)

    @property
    def weekly_offer(self) -> float:
        return round(self.offer_price_per_kg * self.kg_per_week, 2)


def check_offer(product_id: str, kg_per_week: float, discount_pct: float | None,
                offer_price_per_kg: float | None) -> Offer:
    """Validate a discount (percent) or custom price (per kg). Exactly one is given."""
    try:
        p = catalog.product(product_id)
    except KeyError:
        raise OfferRejected(f"Unknown product '{product_id}'. Use a product id from the price list.") from None
    rules = catalog.catalog()["discount_rules"]
    if (discount_pct is None) == (offer_price_per_kg is None):
        raise OfferRejected("Give either discount_pct or offer_price_per_kg, not both.")
    if not 0 < kg_per_week <= 1000:
        raise OfferRejected("kg_per_week must be a realistic weekly volume.")
    if kg_per_week < rules["min_kg_per_week_for_discount"]:
        raise OfferRejected(
            f"Discounts need at least {rules['min_kg_per_week_for_discount']:g} kg a week; this lead is at "
            f"{kg_per_week:g}. Quote the list price, or escalate_to_human if a person should decide.")
    listed, _ = catalog.list_price(p, kg_per_week)
    if discount_pct is not None:
        if not 0 < discount_pct <= rules["max_discount_pct"]:
            raise OfferRejected(
                f"Discounts can be at most {rules['max_discount_pct']:g}%. For anything larger, "
                "escalate_to_human so a person can talk to the lead.")
        price = round(listed * (1 - discount_pct / 100), 2)
    else:
        price = round(offer_price_per_kg, 2)
        if price >= listed:
            raise OfferRejected(f"${price:.2f}/kg is not below the list price (${listed:.2f}/kg); no approval needed.")
        discount_pct = round((1 - price / listed) * 100, 1)
        if discount_pct > rules["max_discount_pct"]:
            raise OfferRejected(
                f"${price:.2f}/kg is {discount_pct:g}% off, over the {rules['max_discount_pct']:g}% limit. "
                "Escalate_to_human for anything larger.")
    if price < p["floor_price_per_kg"]:
        raise OfferRejected("That price is below the lowest price Brewline sells at. Escalate_to_human instead.")
    return Offer(product_id=p["id"], product_name=p["name"], kg_per_week=kg_per_week,
                 list_price_per_kg=listed, offer_price_per_kg=price, discount_pct=round(discount_pct, 1))
