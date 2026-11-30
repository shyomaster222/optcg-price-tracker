"""
app/services/price_sync_service.py

The price-sync guardrail engine.

For every product in the hand-verified price_map.json it:
  1. reads the latest Fuji price (from the tracker DB, matched by exact fuji_url),
  2. reads the current RCJ price (live, from products.json),
  3. computes an undercut target (Fuji x (1 - UNDERCUT_PCT)),
  4. decides AUTO_APPLY / HELD / SKIPPED using the floor + tolerance guardrails,
  5. writes auto-approved prices to Shopify (unless dry-run),
  6. records every decision in the price_sync_log table.

Nothing outside price_map.json is ever touched. Large changes and sub-floor
targets are held for human review rather than applied.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Optional

from flask import current_app
from sqlalchemy import func

from app.extensions import db
from app.models.price import PriceHistory
from app.models.price_sync_log import PriceSyncLog
from app.models.product import Product
from app.models.retailer import Retailer
from app.services import rcj_shopify
from app.services.price_sync_config import load_price_map, load_price_floors

logger = logging.getLogger(__name__)

AUTO_APPLIED = "auto_applied"
HELD = "held"
SKIPPED = "skipped"
ERROR = "error"


def round_price(value: float, mode: str = "dollar") -> float:
    if mode == "99":
        base = round(value)
        return float(base - 0.01) if base >= 1 else round(value, 2)
    if mode == "cent":
        return round(value, 2)
    return float(round(value))  # nearest whole dollar (default)


def _latest_fuji_price(fuji_retailer_id: int, set_code: str, product_type: str,
                       fresh_since: datetime) -> Optional[dict]:
    """Latest fresh Fuji price for this (set_code, product_type).

    Matches on the product identity, not the Fuji URL — so a changed Fuji
    permalink can't silently drop a product from the sync. (set_code, product_type)
    is unique per Fuji product, and set-code detection is now reliable."""
    prod = Product.query.filter_by(set_code=set_code, product_type=product_type).first()
    if prod is None:
        return None
    row = (
        PriceHistory.query
        .filter(
            PriceHistory.retailer_id == fuji_retailer_id,
            PriceHistory.product_id == prod.id,
            PriceHistory.scraped_at >= fresh_since,
        )
        .order_by(PriceHistory.scraped_at.desc())
        .first()
    )
    if row is None:
        return None
    price = row.price_usd if row.price_usd is not None else row.price
    if price is None:
        return None
    return {"price": float(price), "in_stock": bool(row.in_stock),
            "scraped_at": row.scraped_at, "source_url": row.source_url}


def fuji_freshness(fresh_hours: float = 48) -> dict:
    """Data-freshness alarm keyed on the AGE OF THE NEWEST Fuji row overall (a scrape
    outage), NOT per-product skips, so a product Fuji simply doesn't carry can't trip
    it. NO data at all (or no Fuji retailer) counts as stale too."""
    fuji = Retailer.query.filter_by(slug="fujicardshop").first()
    newest = (
        PriceHistory.query.filter_by(retailer_id=fuji.id)
        .order_by(PriceHistory.scraped_at.desc()).first()
    ) if fuji is not None else None
    newest_at = newest.scraped_at if newest else None
    age_hours = (round((datetime.utcnow() - newest_at).total_seconds() / 3600, 1)
                 if newest_at is not None else None)
    return {
        "fuji_last_scraped": newest_at.isoformat() if newest_at else None,
        "fuji_age_hours": age_hours,
        "fuji_stale": newest_at is None or age_hours > fresh_hours,
    }


def run_price_sync() -> dict:
    """Run one sync pass. Returns a summary dict with per-product results."""
    cfg = current_app.config
    dry_run = cfg.get("PRICE_SYNC_DRY_RUN", True)

    summary = {
        "enabled": cfg.get("PRICE_SYNC_ENABLED", False),
        "dry_run": dry_run,
        "results": [],
        "counts": {AUTO_APPLIED: 0, HELD: 0, SKIPPED: 0, ERROR: 0},
        "run_at": datetime.utcnow().isoformat(),
    }
    # Freshness first, so every early return below still carries the stale alarm.
    summary.update(fuji_freshness(cfg.get("FUJI_FRESH_HOURS", 48)))

    if not cfg.get("PRICE_SYNC_ENABLED", False):
        logger.info("price_sync: PRICE_SYNC_ENABLED is false; nothing to do")
        summary["note"] = "disabled"
        return summary

    entries = load_price_map()
    if not entries:
        logger.warning("price_sync: price_map is empty; nothing to do")
        summary["note"] = "empty price_map"
        return summary

    floors = load_price_floors()
    undercut = cfg.get("UNDERCUT_PCT", 0.03)
    tolerance = cfg.get("AUTO_TOLERANCE", 0.05)
    max_drop = cfg.get("MAX_DROP", 0.30)
    rounding = cfg.get("PRICE_ROUNDING", "dollar")
    fresh_since = datetime.utcnow() - timedelta(hours=cfg.get("FUJI_FRESH_HOURS", 48))

    fuji = Retailer.query.filter_by(slug="fujicardshop").first()
    if fuji is None:
        summary["note"] = "fujicardshop retailer missing"
        logger.error("price_sync: fujicardshop retailer not found in DB")
        return summary

    # Current RCJ prices for just the mapped variants, via the authenticated Admin
    # API (avoids the rate-limited public products.json).
    try:
        variant_ids = [int(e["rcj_variant_id"]) for e in entries]
        rcj_prices = rcj_shopify.fetch_prices_by_variant_ids(variant_ids)
    except Exception as exc:
        summary["note"] = f"failed to fetch RCJ prices: {exc}"
        logger.error("price_sync: could not fetch RCJ prices via Admin API: %s", exc)
        return summary

    for e in entries:
        variant_id = int(e["rcj_variant_id"])
        result = {
            "set_code": e.get("set_code"),
            "product_type": e.get("product_type"),
            "rcj_handle": e.get("rcj_handle"),
            "rcj_variant_id": variant_id,
            "fuji_url": e.get("fuji_url"),
            "fuji_price": None,
            "current_price": None,
            "target_price": None,
            "floor_price": None,
            "pct_change": None,
            "inventory": None,
            "action": SKIPPED,
            "reason": "",
            "applied": False,
        }

        # --- current RCJ price ---
        live = rcj_prices.get(variant_id)
        if not live:
            result["reason"] = "variant not found in live RCJ catalog"
            _record(result, dry_run, summary)
            continue
        current = live["price"]
        product_id = live.get("product_id") or e.get("rcj_product_id")
        result["current_price"] = current
        result["inventory"] = live.get("inventory")

        # --- latest Fuji price ---
        fuji_row = _latest_fuji_price(fuji.id, e.get("set_code"), e.get("product_type"), fresh_since)
        if fuji_row is None:
            result["reason"] = "no fresh Fuji price"
            _record(result, dry_run, summary)
            continue
        if not fuji_row["in_stock"]:
            result["reason"] = "Fuji listing out of stock"
            _record(result, dry_run, summary)
            continue
        fuji_price = fuji_row["price"]
        result["fuji_price"] = fuji_price

        if current <= 0:
            result["reason"] = "current RCJ price is zero"
            _record(result, dry_run, summary)
            continue

        # --- target + guardrails ---
        target = round_price(fuji_price * (1 - undercut), rounding)
        configured_floor = floors.get(e.get("set_code"), e.get("product_type"))
        relative_floor = current * (1 - max_drop)
        floor = max(relative_floor, configured_floor) if configured_floor is not None else relative_floor
        change = (target - current) / current

        result["target_price"] = target
        result["floor_price"] = round(floor, 2)
        result["pct_change"] = change

        if target < floor:
            result["action"] = HELD
            result["reason"] = f"target ${target:.0f} below floor ${floor:.0f}"
        elif abs(target - current) < 0.01:
            result["action"] = SKIPPED
            result["reason"] = "already on target"
        elif abs(change) <= tolerance:
            ok, err = rcj_shopify.update_variant_price(product_id, variant_id, target)
            if ok:
                result["action"] = AUTO_APPLIED
                result["applied"] = not dry_run
                result["reason"] = ("dry-run: would apply" if dry_run
                                    else f"applied ${current:.0f} -> ${target:.0f}")
            else:
                result["action"] = ERROR
                result["reason"] = f"Shopify update failed: {err}"
        else:
            result["action"] = HELD
            result["reason"] = f"change {change * 100:+.1f}% exceeds {tolerance * 100:.0f}% tolerance"

        _record(result, dry_run, summary)

    # Products that couldn't be priced because Fuji has no current listing for them.
    summary["fuji_stale_count"] = sum(
        1 for r in summary["results"] if "no fresh Fuji" in (r["reason"] or "")
    )
    summary["out_of_stock"] = sum(
        1 for r in summary["results"] if r.get("inventory") is not None and r["inventory"] <= 0
    )

    db.session.commit()
    logger.info("price_sync: done — %s (fuji_stale=%s, age=%sh)",
                summary["counts"], summary["fuji_stale"], summary.get("fuji_age_hours"))
    return summary


def _record(result: dict, dry_run: bool, summary: dict) -> None:
    """Append to summary and stage a PriceSyncLog row."""
    summary["results"].append(result)
    summary["counts"][result["action"]] = summary["counts"].get(result["action"], 0) + 1
    db.session.add(PriceSyncLog(
        set_code=result["set_code"],
        product_type=result["product_type"],
        rcj_handle=result["rcj_handle"],
        rcj_variant_id=result["rcj_variant_id"],
        fuji_url=result["fuji_url"],
        fuji_price=result["fuji_price"],
        current_price=result["current_price"],
        target_price=result["target_price"],
        floor_price=result["floor_price"],
        pct_change=result["pct_change"],
        action=result["action"],
        reason=result["reason"],
        applied=result["applied"],
        dry_run=dry_run,
    ))


def apply_one(variant_id: int) -> dict:
    """Manually apply the latest held target for a single variant (from /admin/price-review).

    Recomputes against the current live price and writes it, ignoring the tolerance
    gate (this is an explicit human approval) but still respecting the floor."""
    cfg = current_app.config
    entries = {int(e["rcj_variant_id"]): e for e in load_price_map()}
    e = entries.get(int(variant_id))
    if not e:
        return {"ok": False, "error": "variant not in price_map"}

    floors = load_price_floors()
    undercut = cfg.get("UNDERCUT_PCT", 0.03)
    max_drop = cfg.get("MAX_DROP", 0.30)
    rounding = cfg.get("PRICE_ROUNDING", "dollar")
    fresh_since = datetime.utcnow() - timedelta(hours=cfg.get("FUJI_FRESH_HOURS", 48))

    fuji = Retailer.query.filter_by(slug="fujicardshop").first()
    if fuji is None:
        return {"ok": False, "error": "fujicardshop retailer missing"}

    rcj_prices = rcj_shopify.fetch_prices_by_variant_ids([int(variant_id)])
    live = rcj_prices.get(int(variant_id))
    if not live:
        return {"ok": False, "error": "variant not found in live RCJ catalog"}
    current = live["price"]
    product_id = live.get("product_id") or e.get("rcj_product_id")

    fuji_row = _latest_fuji_price(fuji.id, e.get("set_code"), e.get("product_type"), fresh_since)
    if fuji_row is None:
        return {"ok": False, "error": "no fresh Fuji price"}

    target = round_price(fuji_row["price"] * (1 - undercut), rounding)
    configured_floor = floors.get(e.get("set_code"), e.get("product_type"))
    relative_floor = current * (1 - max_drop)
    floor = max(relative_floor, configured_floor) if configured_floor is not None else relative_floor
    if target < floor:
        return {"ok": False, "error": f"target ${target:.0f} below floor ${floor:.0f}"}

    # Manual apply from the review page is an explicit approval -> force a real write.
    ok, err = rcj_shopify.update_variant_price(product_id, variant_id, target, force_live=True)
    db.session.add(PriceSyncLog(
        set_code=e.get("set_code"), product_type=e.get("product_type"),
        rcj_handle=e.get("rcj_handle"), rcj_variant_id=int(variant_id),
        fuji_url=e.get("fuji_url"), fuji_price=fuji_row["price"], current_price=current,
        target_price=target, floor_price=round(floor, 2),
        pct_change=(target - current) / current if current else None,
        action=AUTO_APPLIED if ok else ERROR,
        reason="manual apply" if ok else f"manual apply failed: {err}",
        applied=ok, dry_run=False,
    ))
    db.session.commit()
    if not ok:
        return {"ok": False, "error": err, "target": target, "current": current}
    return {"ok": True, "target": target, "current": current, "applied": True, "dry_run": False}
