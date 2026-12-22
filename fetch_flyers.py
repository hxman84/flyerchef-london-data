#!/usr/bin/env python3
"""
fetch_flyers.py — Weekly grocery flyer fetcher for London, ON (N6G).

Pulls active flyers and priced deals from Flipp's JSON backends using only the
Python 3 standard library, with automatic fallback when summary flyer payloads
omit prices:

  Primary flyer list/items:
    https://dam.flippenterprise.net/api/flipp/flyers
    https://dam.flippenterprise.net/api/flipp/flyers/{id}/flyer_items
    https://dam.flippenterprise.net/api/flipp/flyers/{id}
  Priced-item fallback (when flyer items lack numeric prices):
    https://backflipp.wishabi.com/flipp/items/search

Outputs flyers-london.json with BOTH "name" and "item" fields on every deal for
FlyerChef London compatibility, word-boundary category matching, non-food
exclusions, and a debug sample log line so any upstream schema changes are
immediately visible in GitHub Actions logs.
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

POSTAL_CODE = os.getenv("POSTAL_CODE", "N6G1A1").strip().upper().replace(" ", "")
LOCALE = os.getenv("LOCALE", "en-ca")
OUTPUT_PATH = Path(os.getenv("OUTPUT_PATH", "flyers-london.json"))

PRIMARY_BASE_URL = "https://dam.flippenterprise.net/api/flipp"
FALLBACK_BASE_URL = "https://backflipp.wishabi.com/flipp"

REQUEST_TIMEOUT = 20
MAX_RETRIES = 3
MIN_DELAY_SEC = 0.5
MAX_DELAY_SEC = 1.0

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-CA,en;q=0.9",
    "Origin": "https://flipp.com",
    "Referer": "https://flipp.com/",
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

# Non-food household/personal-care items to exclude from grocery food categories
NON_FOOD_PATTERNS = re.compile(
    r"\b("
    r"dryer sheet|dryer sheets|fabric softener|laundry|detergent|tide|gain|"
    r"fleecy|bounce|bleach|dish soap|dishwasher|paper towel|toilet paper|"
    r"bath tissue|facial tissue|kleenex|napkin|garbage bag|trash bag|"
    r"ziploc|aluminum foil|plastic wrap|parchment|sponge|mop|broom|"
    r"shampoo|conditioner|body wash|soap bar|toothpaste|toothbrush|mouthwash|"
    r"deodorant|razor|shaving|lotion|moisturizer|makeup|mascara|lipstick|"
    r"diaper|baby wipe|cat litter|dog food|cat food|pet food|bird seed|"
    r"battery|batteries|light bulb|extension cord|towel|blanket|pillow|"
    r"candle|air freshener|febreze|lysol|clorox|windex|advil|tylenol|"
    r"vitamin|supplement|band-aid|cough|allergy|lip balm"
    r")\b",
    re.IGNORECASE,
)

# Clean word-boundary category mapping keywords (evaluated in order)
CATEGORY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "Frozen",
        re.compile(
            r"\b(frozen|ice cream|gelato|sorbet|popsicle|pizza|french fries|fries|"
            r"waffles?|hash browns?|perogy|pierogi|perogies|nuggets?|chicken strips?|"
            r"fish sticks?|edamame|lasagna|cool whip|sherbet|freezer)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Produce",
        re.compile(
            r"\b(apples?|bananas?|oranges?|mandarins?|clementines?|lemons?|limes?|"
            r"berries|strawberries|blueberries|raspberries|blackberries|grapes?|"
            r"mangoe?s?|pineapples?|avocados?|melons?|watermelons?|cantaloupes?|"
            r"peaches?|plums?|pears?|kiwis?|pomegranates?|lettuce|romaine|spinach|"
            r"kale|arugula|salad|tomatoes?|cucumbers?|peppers?|bell peppers?|"
            r"onions?|garlic|potatoes?|sweet potatoes?|carrots?|celery|broccoli|"
            r"cauliflower|zucchini|squash|mushrooms?|corn|cabbage|asparagus|"
            r"green beans?|snap peas?|radish(?:es)?|cilantro|parsley|basil|herbs?|"
            r"ginger|beets?|turnips?|produce|fresh fruit|fresh vegetables?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Meat & Seafood",
        re.compile(
            r"\b(chicken|beef|steaks?|ground beef|roast|pork|bacon|sausages?|ham|"
            r"turkey|lamb|veal|ribs?|wings?|thighs?|drumsticks?|breasts?|tenderloin|"
            r"sirloin|brisket|meatballs?|deli|salami|pepperoni|prosciutto|bologna|"
            r"hot dogs?|wieners?|salmon|cod|haddock|tilapia|trout|tuna|shrimp|"
            r"prawns?|scallops?|lobster|crab|mussels?|clams?|fish|seafood|halibut|"
            r"calamari|octopus|prosciutto|pancetta)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Dairy & Eggs",
        re.compile(
            r"\b(milk|cream|butter|margarine|cheese|cheddar|mozzarella|parmesan|"
            r"brie|feta|gouda|ricotta|cream cheese|cottage cheese|yogurt|yoghurt|"
            r"kefir|sour cream|eggs?|eggnog|whipping cream|dairy|oat milk|"
            r"almond milk|soy milk|buttermilk)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Bakery",
        re.compile(
            r"\b(bread|bagels?|buns?|rolls?|croissants?|muffins?|donuts?|doughnuts?|"
            r"pastr(?:y|ies)|pies?|cakes?|cupcakes?|cookies?|brownies?|tortillas?|"
            r"pitas?|naan|flatbread|baguettes?|sourdough|ciabatta|focaccia|rye|"
            r"english muffins?|bakery|loaf|loaves|brioche)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Pantry",
        re.compile(
            r"\b(pasta|spaghetti|penne|macaroni|noodles?|ramen|rice|quinoa|oats?|"
            r"cereal|granola|flour|sugar|salt|olive oil|canola oil|vegetable oil|"
            r"vinegar|sauce|ketchup|mustard|mayo|mayonnaise|relish|soy sauce|salsa|"
            r"broth|stock|soup|canned|beans?|chickpeas?|lentils?|peanut butter|jam|"
            r"jelly|honey|maple syrup|coffee|tea|chocolate|chips?|crackers?|"
            r"pretzels?|popcorn|nuts?|almonds?|cashews?|spices?|seasoning|baking|"
            r"juice|soda|sparkling water|water|snacks?|condiments?|pantry)\b",
            re.IGNORECASE,
        ),
    ),
]

# Broad grocery search terms used when falling back to /items/search
SEARCH_FALLBACK_TERMS = [
    "chicken", "beef", "pork", "bacon", "salmon", "shrimp", "sausage",
    "milk", "cheese", "butter", "eggs", "yogurt", "cream",
    "apples", "bananas", "strawberries", "berries", "grapes", "avocado",
    "tomatoes", "potatoes", "onions", "lettuce", "broccoli", "peppers",
    "bread", "bagels", "buns", "tortillas", "croissant", "baguette",
    "pasta", "rice", "cereal", "coffee", "tea", "olive oil", "soup", "sauce",
    "peanut butter", "juice", "crackers", "chips", "frozen", "pizza", "ice cream",
]


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

def make_sid() -> str:
    """Generate a random 16-digit session ID string (required by Flipp APIs)."""
    return str(random.randint(10**15, (10**16) - 1))


def build_query(extra: dict[str, Any] | None = None) -> str:
    """Build standard Flipp query string with locale, postal code, and fresh sid."""
    params: dict[str, Any] = {
        "locale": LOCALE,
        "postal_code": POSTAL_CODE,
        "sid": make_sid(),
    }
    if extra:
        params.update(extra)
    return urllib.parse.urlencode(params)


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


def fetch_flyers_list() -> tuple[list[dict[str, Any]] | None, str | None]:
    """Try candidate Flipp flyer-list endpoints in order."""
    candidates = [
        ("dam.flippenterprise.net/flyers", f"{PRIMARY_BASE_URL}/flyers?{build_query()}"),
        ("backflipp.wishabi.com/data", f"{FALLBACK_BASE_URL}/data?{build_query()}"),
        ("backflipp.wishabi.com/flyers", f"{FALLBACK_BASE_URL}/flyers?{build_query()}"),
    ]

    for label, url in candidates:
        try:
            print(f"[info] Trying flyer list endpoint: {label}")
            payload = fetch_json(url)
            raw_flyers = (
                payload.get("flyers", payload)
                if isinstance(payload, dict)
                else payload
            )
            if isinstance(raw_flyers, list) and len(raw_flyers) > 0:
                print(f"[info] Loaded {len(raw_flyers)} raw flyer(s) from {label}")
                return raw_flyers, label
            print(f"[warn] Endpoint {label} returned no flyer entries.", file=sys.stderr)
        except Exception as exc:
            print(f"[warn] Endpoint {label} failed ({url}): {exc}", file=sys.stderr)

    return None, None


def fetch_flyer_items(flyer_id: Any) -> list[dict[str, Any]]:
    """
    Fetch items for a single flyer. Prefer /flyer_items variants when available
    since summary /flyers/{id} payloads sometimes omit price fields.
    """
    candidates = [
        f"{PRIMARY_BASE_URL}/flyers/{flyer_id}?{build_query()}",
        f"{PRIMARY_BASE_URL}/flyers/{flyer_id}/flyer_items?{build_query()}",
        f"{FALLBACK_BASE_URL}/flyers/{flyer_id}?{build_query()}",
        f"{FALLBACK_BASE_URL}/flyers/{flyer_id}/flyer_items?{build_query()}",
    ]
    last_err: Exception | None = None
    best_items: list[dict[str, Any]] = []
    for url in candidates:
        try:
            payload = fetch_json(url)
            items = extract_items_from_flyer_payload(payload)
            if not items:
                continue
            # If this endpoint actually includes numeric prices, return immediately
            has_prices = any(parse_price(it)[0] is not None for it in items[:25])
            if has_prices:
                return items
            if len(items) > len(best_items):
                best_items = items
        except Exception as exc:
            last_err = exc
    if best_items:
        return best_items
    if last_err:
        raise last_err
    return []


def fetch_via_search_api() -> tuple[list[dict[str, Any]], dict[str, int], dict[str, int]]:
    """
    Fetch priced deals directly from backflipp.wishabi.com/flipp/items/search
    across all 9 store names plus common grocery keywords.
    """
    print("[info] Querying priced deals via backflipp.wishabi.com/flipp/items/search...")
    queries = list(TARGET_STORES.keys()) + SEARCH_FALLBACK_TERMS
    all_deals: list[dict[str, Any]] = []
    seen_items: set[str] = set()
    store_counts: dict[str, int] = {}
    category_counts: dict[str, int] = {}
    logged_sample = False

    for term in queries:
        polite_sleep()
        url = f"{FALLBACK_BASE_URL}/items/search?{build_query({'q': term})}"
        try:
            payload = fetch_json(url)
        except Exception as exc:
            print(f"[warn] Search failed for '{term}': {exc}", file=sys.stderr)
            continue

        raw_items = payload.get("items", []) if isinstance(payload, dict) else []
        if raw_items and not logged_sample:
            print(f"[debug] sample search item: {json.dumps(raw_items[0], ensure_ascii=False)[:600]}")
            logged_sample = True

        kept = 0
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            store = match_store(str(item.get("merchant_name") or item.get("merchant") or ""))
            if not store:
                continue

            name = str(item.get("name") or "").strip()
            if not name or is_non_food(name):
                continue

            price_num, price_display = parse_price(item)
            if price_num is None:
                continue

            valid_from = parse_iso_date(item.get("valid_from"))
            valid_to = parse_iso_date(item.get("valid_to"))
            category = map_category(name, item.get("category") or item.get("categories"))

            dedup_key = normalize_item_key(store, name, price_display, valid_to)
            if dedup_key in seen_items:
                continue
            seen_items.add(dedup_key)

            all_deals.append(build_deal_record(
                store=store,
                category=category,
                name=name,
                price_num=price_num,
                price_display=price_display,
                unit_info=str(item.get("post_price_text") or "").strip() or None,
                sale_story=str(item.get("sale_story") or "").strip() or None,
                valid_from=valid_from,
                valid_to=valid_to,
                flyer_id=item.get("flyer_id"),
                image_url=item.get("clean_image_url") or item.get("cutout_image_url") or None,
            ))
            store_counts[store] = store_counts.get(store, 0) + 1
            category_counts[category] = category_counts.get(category, 0) + 1
            kept += 1

        if kept:
            print(f"[info]  - search '{term}': added {kept} priced deal(s)")

    return all_deals, store_counts, category_counts


# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------

def build_deal_record(
    store: str,
    category: str,
    name: str,
    price_num: float | None,
    price_display: str,
    unit_info: str | None,
    sale_story: str | None,
    valid_from: str | None,
    valid_to: str | None,
    flyer_id: Any,
    image_url: str | None,
) -> dict[str, Any]:
    """Emit both 'name' (FlyerChef London) and 'item' for full compatibility."""
    return {
        "store": store,
        "category": category,
        "name": name,
        "item": name,
        "price": price_num,
        "price_display": price_display,
        "unit_info": unit_info,
        "sale_story": sale_story,
        "valid_from": valid_from,
        "valid_to": valid_to,
        "flyer_id": flyer_id,
        "image_url": image_url,
    }


def match_store(merchant_name: str) -> str | None:
    """Return canonical store name if merchant matches one of the 9 targets."""
    if not merchant_name:
        return None
    low = merchant_name.strip().lower()
    for canonical, aliases in TARGET_STORES.items():
        if any(alias in low for alias in aliases):
            return canonical
    return None


def is_non_food(item_name: str) -> bool:
    """Exclude obvious non-food household/personal-care items."""
    return bool(NON_FOOD_PATTERNS.search(item_name or ""))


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
    Extract a numeric price (CAD) and a clean display price string across both
    backflipp.wishabi.com and dam.flippenterprise.net schemas.
    """
    pre = str(item.get("pre_price_text") or "").strip()
    post = str(item.get("post_price_text") or "").strip()
    sale_story = str(item.get("sale_story") or "").strip()

    # Check all known numeric/text price fields in priority order
    price_raw = (
        item.get("current_price")
        if item.get("current_price") not in (None, "")
        else item.get("price")
        if item.get("price") not in (None, "")
        else item.get("sale_price")
    )
    price_text = str(
        item.get("price_text")
        or item.get("bottom")
        or ""
    ).strip()

    numeric: float | None = None
    if isinstance(price_raw, (int, float)) and price_raw > 0:
        numeric = round(float(price_raw), 2)
    elif isinstance(price_raw, str):
        m = re.search(r"(\d+(?:\.\d{1,2})?)", price_raw.replace(",", ""))
        if m:
            val = round(float(m.group(1)), 2)
            if val > 0:
                numeric = val

    if numeric is None and price_text:
        if "¢" in price_text:
            m = re.search(r"(\d+)", price_text)
            if m:
                numeric = round(int(m.group(1)) / 100.0, 2)
        else:
            m = re.search(r"\$?\s*(\d+(?:\.\d{1,2})?)", price_text.replace(",", ""))
            if m:
                val = round(float(m.group(1)), 2)
                if val > 0:
                    numeric = val

    # Last-resort check inside description for "$X.XX"
    if numeric is None:
        desc = str(item.get("description") or "").strip()
        m = re.search(r"\$\s*(\d+(?:\.\d{1,2})?)", desc)
        if m:
            numeric = round(float(m.group(1)), 2)
            if not price_text:
                price_text = f"${numeric:.2f}"

    parts = [p for p in (pre, price_text or (f"${numeric:.2f}" if numeric is not None else ""), post) if p]
    display = " ".join(parts).strip()
    if not display:
        display = sale_story or "See Flyer"

    display = re.sub(r"\s+", " ", display).replace("$ ", "$").replace("$$", "$")
    return numeric, display


def map_category(item_name: str, raw_categories: Any = None) -> str:
    """Map an item to one of the 6 core grocery categories using word boundaries."""
    blob_parts = [item_name or ""]
    if isinstance(raw_categories, list):
        blob_parts.extend(str(c) for c in raw_categories)
    elif isinstance(raw_categories, str):
        blob_parts.append(raw_categories)

    text = " ".join(blob_parts)
    for category, pattern in CATEGORY_PATTERNS:
        if pattern.search(text):
            return category
    return "Other"


def extract_items_from_flyer_payload(payload: Any) -> list[dict[str, Any]]:
    """
    Flipp's /flyers/{id} endpoint returns either a dict with an 'items' list
    or occasionally a top-level list depending on edge cache/version.
    """
    if isinstance(payload, dict):
        for key in ("items", "flyer_items"):
            items = payload.get(key)
            if isinstance(items, list):
                return [x for x in items if isinstance(x, dict)]
    elif isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    return []


def select_best_flyers(raw_flyers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Filter to the 9 target stores and deduplicate overlapping flyers."""
    grouped: dict[str, list[dict[str, Any]]] = {}

    for flyer in raw_flyers:
        if not isinstance(flyer, dict):
            continue
        merchant = flyer.get("merchant") or flyer.get("merchant_name") or ""
        canonical = match_store(merchant)
        if not canonical:
            continue

        categories = flyer.get("categories") or []
        cat_text = " ".join(
            str(c).lower() for c in (categories if isinstance(categories, list) else [categories])
        )
        name_text = str(flyer.get("name") or "").lower()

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
    for flyers in grouped.values():
        flyers.sort(key=lambda f: (f["score"], f["valid_from"] or ""), reverse=True)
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
    priced_deals: list[dict[str, Any]] = []
    unpriced_count = 0
    category_counts: dict[str, int] = {}
    store_counts: dict[str, int] = {}
    source_used = "flipp"
    logged_sample = False

    raw_flyers, source_label = fetch_flyers_list()
    if raw_flyers is not None:
        source_used = source_label or "flipp"
        selected_flyers = select_best_flyers(raw_flyers)
        print(f"[info] Matched {len(selected_flyers)} flyer(s) across target stores.")

        seen_items: set[str] = set()
        for flyer in selected_flyers:
            polite_sleep()
            fid = flyer["flyer_id"]
            store = flyer["store"]
            try:
                raw_items = fetch_flyer_items(fid)
            except Exception as exc:
                print(f"[warn] Skipping {store} flyer {fid}: {exc}", file=sys.stderr)
                continue

            if raw_items and not logged_sample:
                print(f"[debug] sample raw item: {json.dumps(raw_items[0], ensure_ascii=False)[:600]}")
                logged_sample = True

            kept_priced = 0
            for item in raw_items:
                name = str(item.get("name") or "").strip()
                if not name or is_non_food(name):
                    continue

                price_num, price_display = parse_price(item)
                if price_num is None:
                    unpriced_count += 1
                    continue

                valid_from = parse_iso_date(item.get("valid_from")) or flyer["valid_from"]
                valid_to = parse_iso_date(item.get("valid_to")) or flyer["valid_to"]
                category = map_category(name, item.get("category") or item.get("categories"))

                dedup_key = normalize_item_key(store, name, price_display, valid_to)
                if dedup_key in seen_items:
                    continue
                seen_items.add(dedup_key)

                priced_deals.append(build_deal_record(
                    store=store,
                    category=category,
                    name=name,
                    price_num=price_num,
                    price_display=price_display,
                    unit_info=str(item.get("post_price_text") or "").strip() or None,
                    sale_story=str(item.get("sale_story") or "").strip() or None,
                    valid_from=valid_from,
                    valid_to=valid_to,
                    flyer_id=fid,
                    image_url=item.get("cutout_image_url") or item.get("clean_image_url") or None,
                ))
                category_counts[category] = category_counts.get(category, 0) + 1
                store_counts[store] = store_counts.get(store, 0) + 1
                kept_priced += 1

            print(f"[info]  - {store} (flyer {fid}): kept {kept_priced} priced deal(s)")

    # If dam.flippenterprise.net omitted prices (fewer than 50 priced items),
    # pull real priced deals via backflipp.wishabi.com/flipp/items/search
    if len(priced_deals) < 50:
        print(
            f"[info] Only {len(priced_deals)} priced deal(s) found from flyer-list "
            f"endpoints ({unpriced_count} lacked prices). Switching to priced search API..."
        )
        search_deals, search_stores, search_cats = fetch_via_search_api()
        if len(search_deals) > len(priced_deals):
            priced_deals = search_deals
            store_counts = search_stores
            category_counts = search_cats
            source_used = "backflipp.wishabi.com/items/search"

    if not priced_deals:
        print("[error] No priced deals retrieved from any Flipp endpoint.", file=sys.stderr)
        return 1

    priced_deals.sort(
        key=lambda d: (
            d["store"],
            d["category"],
            d["price"] if d["price"] is not None else 999999.0,
            d["name"].lower(),
        )
    )

    output = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "postal_code": POSTAL_CODE,
        "source": source_used,
        "total_deals": len(priced_deals),
        "unpriced_skipped": unpriced_count,
        "stores": dict(sorted(store_counts.items())),
        "categories": dict(sorted(category_counts.items())),
        "deals": priced_deals,
    }

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(json.dumps(output, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"[info] Wrote {len(priced_deals)} priced deals to {OUTPUT_PATH} (source: {source_used})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
