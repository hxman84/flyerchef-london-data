#!/usr/bin/env python3
"""
fetch_flyers.py — Weekly grocery flyer fetcher for London, ON (N6G).

Pulls active flyers from Flipp's public JSON backend (backflipp.wishabi.com),
filters to the 9 major London, ON grocery banners, deduplicates overlapping
flyers/items, maps items into clean categories, and writes flyers-london.json
using only the Python 3 standard library.

Note: This uses unofficial endpoints. Use gently (weekly cron is plenty) and
verify compliance with applicable Terms of Service for non-personal use.
"""

from __future__ import annotations

import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

POSTAL_CODE = os.getenv("POSTAL_CODE", "N6G").strip().upper()
LOCALE = os.getenv("LOCALE", "en-ca")
OUTPUT_PATH = Path(os.getenv("OUTPUT_PATH", "flyers-london.json"))

BASE_URL = "https://backflipp.wishabi.com/flipp"
REQUEST_TIMEOUT = 20
MAX_RETRIES = 3
MIN_DELAY_SEC = 0.8
MAX_DELAY_SEC = 1.6

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (compatible; FlyerChefLondonSync/1.0; "
        "+https://github.com/example/flyerchef-sync)"
    ),
    "Accept": "application/json",
}

# Canonical store name -> lowercase substring aliases matched against Flipp's merchant name
TARGET_STORES: dict[str, tuple[str, ...]] = {
    "No Frills": ("no frills", "nofrills"),
    "FreshCo": ("freshco", "fresh co"),
    "Food Basics": ("food basics", "foodbasics"),
    "Real Canadian Superstore": ("real canadian superstore", "superstore"),
    "Giant Tiger": ("giant tiger",),
    "Walmart Canada": ("walmart",),
    "Metro": ("metro",),
    "Sobeys": ("sobeys",),
    "Loblaws": ("loblaws",),
}

# Clean category mapping keywords (evaluated in order)
CATEGORY_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    (
        "Frozen",
        (
            "frozen", "ice cream", "gelato", "sorbet", "popsicle", "pizza",
            "french fries", "fries", "waffle", "hash brown", "perogy", "pierogi",
            "nugget", "chicken strip", "fish stick", "edamame", "tv dinner",
            "lasagna", "frozen fruit", "frozen veg", "cool whip", "sherbet",
        ),
    ),
    (
        "Produce",
        (
            "apple", "banana", "orange", "mandarin", "clementine", "lemon", "lime",
            "berry", "strawberr", "blueberr", "raspberr", "blackberr", "grape",
            "mango", "pineapple", "avocado", "melon", "watermelon", "cantaloupe",
            "peach", "plum", "pear", "kiwi", "pomegranate", "lettuce", "romaine",
            "spinach", "kale", "arugula", "salad", "tomato", "cucumber", "pepper",
            "bell pepper", "onion", "garlic", "potato", "sweet potato", "carrot",
            "celery", "broccoli", "cauliflower", "zucchini", "squash", "mushroom",
            "corn", "cabbage", "asparagus", "green bean", "snap pea", "radish",
            "cilantro", "parsley", "basil", "herb", "ginger", "beets", "turnip",
            "produce", "fresh fruit", "fresh vegetable", "organic",
        ),
    ),
    (
        "Meat & Seafood",
        (
            "chicken", "beef", "steak", "ground beef", "roast", "pork", "bacon",
            "sausage", "ham", "turkey", "lamb", "veal", "rib", "wing", "thigh",
            "drumstick", "breast", "tenderloin", "sirloin", "brisket", "meatball",
            "deli", "salami", "pepperoni", "prosciutto", "bologna", "hot dog",
            "wiener", "salmon", "cod", "haddock", "tilapia", "trout", "tuna",
            "shrimp", "prawn", "scallop", "lobster", "crab", "mussel", "clam",
            "fish", "seafood", "halibut", "sole", "calamari", "octopus",
        ),
    ),
    (
        "Dairy & Eggs",
        (
            "milk", "cream", "half & half", "butter", "margarine", "cheese",
            "cheddar", "mozzarella", "parmesan", "brie", "feta", "gouda",
            "ricotta", "cream cheese", "cottage cheese", "yogurt", "yoghurt",
            "kefir", "sour cream", "egg", "eggs", "eggnog", "whipping cream",
            "dairy", "oat milk", "almond milk", "soy milk", "plant-based milk",
        ),
    ),
    (
        "Bakery",
        (
            "bread", "bagel", "bun", "roll", "croissant", "muffin", "donut",
            "doughnut", "pastry", "pie", "cake", "cupcake", "cookie", "brownie",
            "tortilla", "pita", "naan", "flatbread", "baguette", "sourdough",
            "ciabatta", "focaccia", "rye", "english muffin", "bakery", "loaf",
        ),
    ),
    (
        "Pantry",
        (
            "pasta", "spaghetti", "penne", "macaroni", "noodle", "ramen", "rice",
            "quinoa", "oat", "cereal", "granola", "flour", "sugar", "salt",
            "oil", "olive oil", "canola", "vinegar", "sauce", "pasta sauce",
            "tomato paste", "ketchup", "mustard", "mayo", "mayonnaise", "relish",
            "soy sauce", "salsa", "broth", "stock", "soup", "canned", "bean",
            "chickpea", "lentil", "peanut butter", "jam", "jelly", "honey",
            "maple syrup", "coffee", "tea", "chocolate", "chip", "cracker",
            "pretzel", "popcorn", "nut", "almond", "cashew", "spice", "seasoning",
            "baking", "juice", "soda", "pop", "sparkling water", "water",
            "snack", "bar", "wrap", "cereal bar", "condiment", "pantry",
        ),
    ),
]


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

def fetch_json(url: str) -> Any:
    """Fetch JSON with retries, exponential backoff, and friendly errors."""
    last_err: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        req = urllib.request.Request(url, headers=HEADERS, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            last_err = exc
            # Retry only on rate-limit or transient server errors
            if exc.code in (429, 500, 502, 503, 504) and attempt < MAX_RETRIES:
                sleep_s = (2 ** attempt) + random.uniform(0.2, 0.8)
                print(
                    f"[warn] HTTP {exc.code} for {url} (attempt {attempt}/{MAX_RETRIES}); "
                    f"retrying in {sleep_s:.1f}s",
                    file=sys.stderr,
                )
                time.sleep(sleep_s)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_err = exc
            if attempt < MAX_RETRIES:
                sleep_s = (2 ** attempt) + random.uniform(0.2, 0.8)
                print(
                    f"[warn] {type(exc).__name__} for {url} (attempt {attempt}/{MAX_RETRIES}); "
                    f"retrying in {sleep_s:.1f}s",
                    file=sys.stderr,
                )
                time.sleep(sleep_s)
                continue
            raise
    if last_err:
        raise last_err


def polite_sleep() -> None:
    """Pause briefly between requests to avoid hammering Flipp's backend."""
    time.sleep(random.uniform(MIN_DELAY_SEC, MAX_DELAY_SEC))


# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------

def match_store(merchant_name: str) -> str | None:
    """Return canonical store name if merchant matches one of the 9 targets."""
    if not merchant_name:
        return None
    low = merchant_name.strip().lower()
    for canonical, aliases in TARGET_STORES.items():
        if any(alias in low for alias in aliases):
            return canonical
    return None


def parse_iso_date(raw: Any) -> str | None:
    """Normalize a Flipp timestamp/date into YYYY-MM-DD (or None)."""
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if len(cleaned) >= 10 and re.match(r"^\d{4}-\d{2}-\d{2}", cleaned):
        return cleaned[:10]
    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d")
    except ValueError:
        return None


def parse_price(item: dict[str, Any]) -> tuple[float | None, str]:
    """
    Extract a numeric price (CAD) and a clean display price string.
    Handles missing prices, range strings (e.g., '$2.99-$4.99'), multi-buys
    (e.g., '2/$5'), and cent values (e.g., '99¢').
    """
    pre = str(item.get("pre_price_text") or "").strip()
    price_raw = item.get("current_price")
    price_text = str(item.get("price_text") or "").strip()
    post = str(item.get("post_price_text") or "").strip()
    sale_story = str(item.get("sale_story") or "").strip()

    numeric: float | None = None
    if isinstance(price_raw, (int, float)):
        numeric = round(float(price_raw), 2)
    elif isinstance(price_raw, str):
        # Try parsing numeric string like "4.99" or "$4.99"
        m = re.search(r"(\d+(?:\.\d{1,2})?)", price_raw.replace(",", ""))
        if m:
            numeric = round(float(m.group(1)), 2)

    if numeric is None and price_text:
        if "¢" in price_text:
            m = re.search(r"(\d+)", price_text)
            if m:
                numeric = round(int(m.group(1)) / 100.0, 2)
        else:
            m = re.search(r"\$?\s*(\d+(?:\.\d{1,2})?)", price_text.replace(",", ""))
            if m:
                numeric = round(float(m.group(1)), 2)

    # Build a readable display string preserving range/multi-buy context
    parts = [p for p in (pre, price_text or (f"${numeric:.2f}" if numeric is not None else ""), post) if p]
    display = " ".join(parts).strip()
    if not display:
        display = sale_story or "See Flyer"

    # Normalize spacing like "$ 2.99" -> "$2.99"
    display = re.sub(r"\s+", " ", display).replace("$ ", "$")
    return numeric, display


def map_category(item_name: str, raw_categories: Any = None) -> str:
    """Map an item to one of the 6 core grocery categories (or 'Other')."""
    blob_parts = [item_name or ""]
    if isinstance(raw_categories, list):
        blob_parts.extend(str(c) for c in raw_categories)
    elif isinstance(raw_categories, str):
        blob_parts.append(raw_categories)

    text = " ".join(blob_parts).lower()
    for category, keywords in CATEGORY_KEYWORDS:
        if any(kw in text for kw in keywords):
            return category
    return "Other"


def extract_items_from_flyer_payload(payload: Any) -> list[dict[str, Any]]:
    """
    Flipp's /flyers/{id} endpoint returns either a dict with an 'items' list
    or occasionally a top-level list depending on edge cache/version.
    """
    if isinstance(payload, dict):
        items = payload.get("items")
        if isinstance(items, list):
            return items
    elif isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    return []


def select_best_flyers(raw_flyers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Filter to the 9 target stores and deduplicate overlapping flyers.
    When a store publishes multiple active flyers (e.g., weekly grocery vs.
    seasonal/preview), prefer grocery flyers with the most recent valid_from.
    """
    grouped: dict[str, list[dict[str, Any]]] = {}

    for flyer in raw_flyers:
        merchant = flyer.get("merchant") or flyer.get("merchant_name") or ""
        canonical = match_store(merchant)
        if not canonical:
            continue

        categories = flyer.get("categories") or []
        cat_text = " ".join(str(c).lower() for c in (categories if isinstance(categories, list) else [categories]))
        name_text = str(flyer.get("name") or "").lower()

        # Score flyers so the primary weekly grocery flyer wins ties
        score = 0
        if "grocer" in cat_text or "grocer" in name_text or "weekly" in name_text:
            score += 10
        if any(skip in name_text for skip in ("garden", "patio", "electronics", "holiday decor", "pharmacy")):
            score -= 5

        entry = {
            "store": canonical,
            "flyer_id": flyer.get("id") or flyer.get("flyer_id"),
            "name": flyer.get("name") or "",
            "valid_from": parse_iso_date(flyer.get("valid_from")),
            "valid_to": parse_iso_date(flyer.get("valid_to")),
            "score": score,
        }
        if not entry["flyer_id"]:
            continue

        grouped.setdefault(canonical, []).append(entry)

    selected: list[dict[str, Any]] = []
    for store, flyers in grouped.items():
        # Sort highest score first, then newest valid_from
        flyers.sort(key=lambda f: (f["score"], f["valid_from"] or ""), reverse=True)
        # Keep the top primary flyer per store (plus a second only if dates differ cleanly)
        seen_ranges: set[tuple[str | None, str | None]] = set()
        for f in flyers:
            date_key = (f["valid_from"], f["valid_to"])
            if date_key in seen_ranges:
                continue
            seen_ranges.add(date_key)
            selected.append(f)
            if len(seen_ranges) >= 2:
                break

    return selected


def normalize_item_key(store: str, name: str, price_display: str, valid_to: str | None) -> str:
    """Create a deterministic deduplication key for a flyer item."""
    clean_name = re.sub(r"[^a-z0-9]+", " ", name.lower()).strip()
    clean_price = re.sub(r"\s+", "", price_display.lower())
    return f"{store.lower()}|{clean_name}|{clean_price}|{valid_to or ''}"


# ---------------------------------------------------------------------------
# Main workflow
# ---------------------------------------------------------------------------

def main() -> int:
    print(f"[info] Fetching active flyers for postal code {POSTAL_CODE}...")
    query = urllib.parse.urlencode({"postal_code": POSTAL_CODE, "locale": LOCALE})
    flyers_url = f"{BASE_URL}/flyers?{query}"

    flyers_payload = fetch_json(flyers_url)
    raw_flyers = flyers_payload.get("flyers", flyers_payload) if isinstance(flyers_payload, dict) else flyers_payload
    if not isinstance(raw_flyers, list):
        print("[error] Unexpected flyers response shape from Flipp.", file=sys.stderr)
        return 1

    selected_flyers = select_best_flyers(raw_flyers)
    print(f"[info] Matched {len(selected_flyers)} flyer(s) across target stores.")

    all_deals: list[dict[str, Any]] = []
    seen_items: set[str] = set()
    category_counts: dict[str, int] = {}
    store_counts: dict[str, int] = {}

    for flyer in selected_flyers:
        polite_sleep()
        fid = flyer["flyer_id"]
        store = flyer["store"]
        items_url = f"{BASE_URL}/flyers/{fid}?{query}"

        try:
            items_payload = fetch_json(items_url)
        except Exception as exc:
            print(f"[warn] Skipping {store} flyer {fid}: {exc}", file=sys.stderr)
            continue

        raw_items = extract_items_from_flyer_payload(items_payload)
        kept = 0
        for item in raw_items:
            name = str(item.get("name") or "").strip()
            if not name:
                continue

            price_num, price_display = parse_price(item)
            valid_from = parse_iso_date(item.get("valid_from")) or flyer["valid_from"]
            valid_to = parse_iso_date(item.get("valid_to")) or flyer["valid_to"]
            category = map_category(name, item.get("category") or item.get("categories"))

            dedup_key = normalize_item_key(store, name, price_display, valid_to)
            if dedup_key in seen_items:
                continue
            seen_items.add(dedup_key)

            deal = {
                "store": store,
                "category": category,
                "item": name,
                "price": price_num,
                "price_display": price_display,
                "unit_info": str(item.get("post_price_text") or "").strip() or None,
                "sale_story": str(item.get("sale_story") or "").strip() or None,
                "valid_from": valid_from,
                "valid_to": valid_to,
                "flyer_id": fid,
                "image_url": item.get("cutout_image_url") or item.get("clean_image_url") or None,
            }
            all_deals.append(deal)
            category_counts[category] = category_counts.get(category, 0) + 1
            store_counts[store] = store_counts.get(store, 0) + 1
            kept += 1

        print(f"[info]  - {store} (flyer {fid}): kept {kept} unique deal(s)")

    # Sort cleanly by store, category, then numeric price (missing prices last)
    all_deals.sort(
        key=lambda d: (
            d["store"],
            d["category"],
            d["price"] if d["price"] is not None else 999999.0,
            d["item"].lower(),
        )
    )

    output = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "postal_code": POSTAL_CODE,
        "source": "flipp",
        "total_deals": len(all_deals),
        "stores": dict(sorted(store_counts.items())),
        "categories": dict(sorted(category_counts.items())),
        "deals": all_deals,
    }

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(json.dumps(output, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"[info] Wrote {len(all_deals)} total deals to {OUTPUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
