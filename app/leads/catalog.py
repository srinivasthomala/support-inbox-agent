"""Brewline's wholesale price list (fictional demo data) and the price maths.

The agent never does arithmetic on prices: it calls ``quote`` and quotes
the numbers it gets back. The file is versioned with the code, so a price
change is a reviewed commit, and the floor prices used by the discount rules
live next to the list prices they protect.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

CATALOG_PATH = Path(__file__).with_name("catalog.json")


@lru_cache
def catalog() -> dict:
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


def products() -> dict[str, dict]:
    return {p["id"]: p for p in catalog()["products"]}


def product(product_id: str) -> dict:
    found = products().get(product_id.strip().lower())
    if found is None:
        raise KeyError(product_id)
    return found


@dataclass
class Quote:
    product_id: str
    product_name: str
    kg_per_week: float
    price_per_kg: float
    tier_min_kg: float
    weekly_total: float
    four_week_total: float
    delivery_per_week: float
    below_minimum: bool
    next_tier: dict | None

    def as_dict(self) -> dict:
        return {
            "product_id": self.product_id, "product": self.product_name, "kg_per_week": self.kg_per_week,
            "price_per_kg": self.price_per_kg, "price_tier": f"{self.tier_min_kg:g} kg a week or more",
            "weekly_total": self.weekly_total, "four_week_total": self.four_week_total,
            "delivery_per_week": self.delivery_per_week, "below_minimum_order": self.below_minimum,
            "next_tier": self.next_tier,
        }


def list_price(p: dict, kg_per_week: float) -> tuple[float, float]:
    """(price per kg, tier minimum) for this weekly volume. Below the smallest tier
    the smallest tier's price applies (and the order is under the minimum)."""
    tiers = sorted(p["tiers"], key=lambda t: t["min_kg"])
    chosen = tiers[0]
    for t in tiers:
        if kg_per_week >= t["min_kg"]:
            chosen = t
    return chosen["price_per_kg"], chosen["min_kg"]


def quote(product_id: str, kg_per_week: float, price_per_kg: float | None = None) -> Quote:
    p = product(product_id)
    c = catalog()
    listed, tier_min = list_price(p, kg_per_week)
    price = listed if price_per_kg is None else price_per_kg
    weekly = round(price * kg_per_week, 2)
    delivery = 0.0 if kg_per_week >= c["free_delivery_min_kg"] else c["delivery_fee"]
    tiers = sorted(p["tiers"], key=lambda t: t["min_kg"])
    nxt = next(({"at_kg_per_week": t["min_kg"], "price_per_kg": t["price_per_kg"]}
                for t in tiers if t["min_kg"] > kg_per_week), None)
    return Quote(
        product_id=p["id"], product_name=p["name"], kg_per_week=kg_per_week, price_per_kg=round(price, 2),
        tier_min_kg=tier_min, weekly_total=weekly, four_week_total=round(weekly * 4, 2),
        delivery_per_week=delivery, below_minimum=kg_per_week < tiers[0]["min_kg"], next_tier=nxt,
    )


def public_view() -> dict:
    """What the agent sees when it reads the price list (no floor prices)."""
    c = catalog()
    return {
        "currency": c["currency"],
        "products": [
            {k: v for k, v in p.items() if k != "floor_price_per_kg"} for p in c["products"]
        ],
        "terms": c["terms"],
        "note": "Quote prices only from this list or from quote_price. Discounts need a person's approval.",
    }


def known_amounts() -> set[float]:
    """Every dollar figure the price list itself contains."""
    c = catalog()
    amounts = {round(c["delivery_fee"], 2)}
    for p in c["products"]:
        amounts.update(round(t["price_per_kg"], 2) for t in p["tiers"])
    return amounts
