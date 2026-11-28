"""Spyhopper deal hunter, version 3.

Works from a buy list (buylist.yaml) of items with known SOLD prices, not
from asking prices. For every item it works out the most you can pay and
still make the target profit, then asks eBay only for listings at or under
that price. Anything that clears the bar goes to ntfy on your phone with
Bought / Pass / Wrong buttons, and every alert is logged to alerts.csv.

Searches per item:
  bin      newest Buy It Now listings under the max price
  auction  auctions ending soon with the current bid under the max bid
  typo     the same, searched under common misspellings
  lot      lots of the item, valued per piece

Environment: EBAY_CLIENT_ID, EBAY_CLIENT_SECRET, NTFY_TOPIC
Optional: DRY_RUN=1 (print instead of send), HUNT_ONCE=1 (one pass),
          HUNT_RUN_SECONDS (default 5.5 hours)
"""

import base64
import csv
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import requests
import yaml
from zoneinfo import ZoneInfo

HERE = Path(__file__).parent
BUYLIST_PATH = HERE / "buylist.yaml"
SEEN_PATH = HERE / "seen.json"
STATE_PATH = HERE / "state.json"
ALERTS_PATH = HERE / "alerts.csv"
TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
NTFY = "https://ntfy.sh/"
TOKEN_MAX_AGE = 90 * 60  # eBay tokens last 2 hours; refresh well before
LOT_WORDS = ["lot", "bundle", "wholesale", "bulk"]
ALERT_FIELDS = ["sent_at", "item", "kind", "listing_id", "url", "title", "condition",
                "price", "offer_price", "ship_in", "landed", "resale_est", "profit_est", "max_price",
                "count", "outcome", "outcome_at", "resale_actual", "notes"]
CALLS = {"n": 0}
MIN_DROP = 2.00      # a repeat listing alerts again only if its price fell by at least this much
KEEP_DAYS = 21       # how long the scanner remembers an alert
FEEDBACK_EVERY = 60  # seconds between checks for your Bought / Wrong taps


# ---------- text helpers ----------

def norm(text):
    text = (text or "").lower().replace("'", "").replace("’", "")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " " + " ".join(text.split()) + " "


def has(title_n, term):
    return norm(term) in title_n


def any_word(title_n, words):
    return any(has(title_n, w) for w in words or [])


LOOKALIKE = re.compile(r" like (?!new )| vibes? | aesthetic | esque | comparable | similar ")

LOT_PATTERNS = [
    r"\blot of (\d{1,3})\b",
    r"\b(\d{1,3}) ?(?:pairs?|pcs?|pieces?|items?|jackets|shirts|pants|shorts|sweaters)\b",
    r"\blot (?:of )?\(?(\d{1,3})\)?\b",
    r"\b(\d{1,3}) ?x\b",
    r"\bset of (\d{1,3})\b",
]


def lot_count(title, max_lot):
    """Pieces in a lot, or None if the title doesn't say clearly."""
    t = title.lower()
    t = re.sub(r"\bsizes?:? ?\d{1,2}(?: ?(?:&|and|/|,) ?\d{1,2})*\b", " ", t)
    t = re.sub(r"\b\d{2} ?x ?\d{2}\b", " ", t)
    t = re.sub(r"\b[wl]\d{2}\b", " ", t)
    found = set()
    for pat in LOT_PATTERNS:
        for m in re.finditer(pat, t):
            n = int(m.group(1))
            if 2 <= n <= max_lot:
                found.add(n)
    return found.pop() if len(found) == 1 else None


def money(obj):
    try:
        return float(obj["value"])
    except (TypeError, KeyError, ValueError):
        return None


# ---------- buy list and the money math ----------

# Money settings an item or a group may change for itself (see "costs:" in buylist.yaml).
COST_KEYS = {"target_profit", "fee_rate", "promo_rate", "fee_fixed", "buyer_shipping", "postage_out",
             "buy_tax_rate", "unknown_ship_in", "typical_ship_in", "lot_piece_factor", "max_lot_size",
             "lot_buyer_shipping", "lot_postage_out", "mixed_lot_factor", "best_offer_discount"}


def costs_for(it, groups, base):
    """The settings one item uses: global settings, then its group's costs, then its own costs."""
    merged = dict(base)
    layers = []
    if it.get("group"):
        if it["group"] not in groups:
            raise ValueError(f"{it['name']}: group '{it['group']}' is not defined under groups:")
        layers.append((f"group {it['group']}", groups[it["group"]].get("costs") or {}))
    layers.append((it["name"], it.get("costs") or {}))
    for label, costs in layers:
        bad = set(costs) - COST_KEYS
        if bad:
            raise ValueError(f"{label}: unknown cost setting {sorted(bad)}. Allowed: {sorted(COST_KEYS)}")
        merged.update({k: float(v) for k, v in costs.items() if v not in (None, "")})
    return merged


def link_mixed(items):
    """Set up mixed brand lots. An item with mixed: true values a lot from the brands named in its
    title, using the lowest price among them, so one cheap brand can't make a lot look better than it is.
    Each brand item in the same group needs a brand: word. The mixed item is on whenever any of them is."""
    for it in items:
        if not it.get("mixed"):
            continue
        members = [m for m in items if m is not it and m.get("group") == it.get("group")
                   and m.get("brand") and m["sold"]]
        it["members"] = members
        it["brand_items"] = [m for m in items if m is not it and m.get("group") == it.get("group") and m.get("brand")]
        it["sold"] = {c: max(m["sold"][c] for m in members if c in m["sold"])  # upper bound, for the search cap
                      for c in ("used", "new") if any(c in m["sold"] for m in members)}


def load_buylist(path=BUYLIST_PATH):
    cfg = yaml.safe_load(Path(path).read_text())
    cfg["groups"] = cfg.get("groups") or {}
    cfg["settings"].setdefault("typical_ship_in", 8.0)
    cfg["settings"].setdefault("mixed_lot_factor", 1.0)     # 0.9 = value mixed brand lots 10% lower
    cfg["settings"].setdefault("quiet_hours", None)         # {start: 23, end: 7, timezone: ...}: hold phone alerts overnight
    cfg["settings"].setdefault("best_offer_discount", 0.0)  # 0.20 = assume sellers take 20% off on Best Offer
    cfg["exclude_words"] = [str(w) for w in cfg.get("exclude_words") or []]
    cfg["damage_words"] = [str(w) for w in cfg.get("damage_words") or []]
    items = []
    for it in cfg.get("items") or []:
        it["query"] = str(it["query"])
        it.setdefault("name", it["query"])
        it["must"] = [[str(t) for t in (g if isinstance(g, list) else [g])] for g in (it.get("must") or [])]
        it["skip"] = [str(t) for t in (it.get("skip") or [])]
        it["typos"] = [str(t) for t in (it.get("typos") or [])]
        sold = it.get("sold") or {}
        it["sold"] = {k: float(v) for k, v in sold.items() if k in ("used", "new") and v not in (None, "", 0)}
        it["s"] = costs_for(it, cfg["groups"], cfg["settings"])
        it["brand"] = str(it["brand"]) if it.get("brand") else None
        items.append(it)
    link_mixed(items)
    cfg["items"] = items
    return cfg


def net_per_piece(resale, s):
    """What one sale puts in your pocket before you pay for the item."""
    rate = s["fee_rate"] + s["promo_rate"]
    gross = resale + s["buyer_shipping"]
    return gross - rate * gross - s["fee_fixed"] - s["postage_out"]


def net_total(resale, count, s):
    """What a sale of `count` pieces puts in your pocket before you pay for the items.

    Single pieces, and lots when no lot shipping is set, pay shipping and the per order fee
    on every piece (the cautious default). If lot_buyer_shipping and lot_postage_out are both
    set, a lot is treated as one parcel: one shipping charge, one label, one per order fee.
    A small lot never costs more to ship than the same pairs sent one by one, so the lot
    label is the smaller of lot_postage_out and postage_out times the pair count (same for
    what the buyer pays).
    """
    if count > 1 and s.get("lot_buyer_shipping") is not None and s.get("lot_postage_out") is not None:
        label = min(s["lot_postage_out"], s["postage_out"] * count)
        buyer = min(s["lot_buyer_shipping"], s["buyer_shipping"] * count)
        gross = resale * count + buyer
        return gross - (s["fee_rate"] + s["promo_rate"]) * gross - s["fee_fixed"] - label
    return net_per_piece(resale, s) * count


def landed(price, ship_in, s):
    return (price + ship_in) * (1 + s["buy_tax_rate"])


def profit(resale, price, ship_in, s, count=1):
    return net_total(resale, count, s) - landed(price, ship_in, s)


def max_price(resale, ship_in, s, count=1):
    """Highest item price (before shipping and tax) that still clears the target."""
    room = net_total(resale, count, s) - s["target_profit"]
    return room / (1 + s["buy_tax_rate"]) - ship_in


def condition_of(item):
    c = (item.get("condition") or "").lower()
    if c.startswith("new") and "defect" not in c:
        return "new"
    return "used"


def first_word(title_n, words):
    return next((w for w in words or [] if has(title_n, w)), None)


def blocked_word(title_n, words):
    """Like first_word, but also catches plurals and possessives: "toddler" blocks "Toddlers",
    "kids" blocks "Kids's" (which becomes "kidss" once the apostrophe is dropped)."""
    return next((w for w in words or [] if has(title_n, w) or has(title_n, w + "s") or has(title_n, w + "ss")), None)


def squashed_has(title_n, word):
    """True if word shows up once the title's spaces are taken out (so "RetroX" still counts as "retro"),
    but only when the match stays inside one title word or starts and ends on whole words.
    That stops "short sleeve" (squashed to "shortsleeve") from counting as "shorts"."""
    words = title_n.split()
    squashed = "".join(words)
    edges, pos = set(), 0
    for w in words:
        edges.add(pos)
        pos += len(w)
    edges.add(pos)
    start = squashed.find(word)
    while start != -1:
        end = start + len(word)
        inside_one = not any(start < e < end for e in edges)
        if inside_one or (start in edges and end in edges):
            return True
        start = squashed.find(word, start + 1)
    return False


def title_problem(title_n, it, cfg):
    """Why a title is ruled out, in plain words, or None if it's fine."""
    w = blocked_word(title_n, cfg["exclude_words"])
    if w:
        return f'blocked word "{w}"'
    w = first_word(title_n, it["skip"])
    if w:
        return f'skip word "{w}"'
    w = first_word(title_n, cfg["damage_words"])
    if w:
        return f'damage word "{w}"'
    if LOOKALIKE.search(title_n):
        return "lookalike wording (like, vibe, similar)"
    # a mixed brand lot item matches on must: and skip: only; its query words are just search text
    for word in ([] if it.get("mixed") else norm(it["query"]).split()):
        if f" {word} " not in title_n and not (len(word) > 3 and squashed_has(title_n, word)):
            return f'title missing "{word}"'
    for g in it["must"]:
        if not any_word(title_n, g):
            return "title missing " + " or ".join(f'"{x}"' for x in g)
    return None


def title_ok(title_n, it, cfg):
    return title_problem(title_n, it, cfg) is None


def fix_typos(title_n, it):
    for t in it["typos"]:
        title_n = title_n.replace(norm(t), norm(it["query"]))
    return title_n


def is_lot(title_n):
    return any_word(title_n, LOT_WORDS)


# ---------- evaluating one listing ----------

def ship_in_of(listing, s):
    for o in listing.get("shippingOptions") or []:
        c = money(o.get("shippingCost"))
        if c is not None:
            return c, False
    return s["unknown_ship_in"], True


def seller_ok(listing, s):
    seller = listing.get("seller") or {}
    try:
        return (int(seller.get("feedbackScore", 0)) >= s["min_seller_feedback"]
                and float(seller.get("feedbackPercentage", 0)) >= s["min_seller_percent"])
    except (TypeError, ValueError):
        return False


def evaluate(listing, it, kind, cfg, now, why=None):
    """Return a deal dict, or None. kind is bin, auction, typo or lot.
    Pass a list as why to learn the reason a listing was skipped (used for the daily check)."""
    def no(reason):
        if why is not None:
            why.append(reason)
        return None

    s = it["s"]
    title = listing.get("title") or ""
    tn = norm(title)
    if kind == "typo":
        tn = fix_typos(tn, it)
    problem = title_problem(tn, it, cfg)
    if problem:
        return no(problem)
    if not seller_ok(listing, s):
        return no("seller feedback too low")
    cond = condition_of(listing)
    resale = it["sold"].get(cond)
    if it.get("mixed"):
        if kind != "lot":
            return None
        named = [m for m in it["brand_items"] if has(tn, m["brand"])]
        # a brand only lends its price when the lot also fits that brand's own must: words, so
        # "lot of OP swim trunks" is not valued at the OP corduroy price
        # (singulars count here, since lot titles often say "Short Lot")
        loose = lambda g: any(has(tn, w) or (w.endswith("s") and has(tn, w[:-1])) for w in g)
        prices = [m["sold"].get(cond) if all(loose(g) for g in m["must"]) else None for m in named]
        # every brand named must have a price, or the lot can't be valued safely; then use the lowest
        resale = round(min(prices) * s["mixed_lot_factor"], 2) if named and all(prices) else None
        if not resale:
            return no("lot names a brand with no price, or no brand")
    if not resale:
        return no(f"{cond} listing, but you only priced {'new' if cond == 'used' else 'used'}")

    lot = is_lot(tn)
    if kind == "lot" and not lot:
        return no("not a lot")
    count = 1
    if lot:
        count = lot_count(title, s["max_lot_size"])
        if not count:
            return no("lot with no clear count")
        resale = round(resale * s["lot_piece_factor"], 2)

    auction = "AUCTION" in (listing.get("buyingOptions") or []) and "FIXED_PRICE" not in (listing.get("buyingOptions") or [])
    if auction:
        price = money(listing.get("currentBidPrice")) or money(listing.get("price"))
        end = listing.get("itemEndDate")
        if not end:
            return no("auction with no end time")
        hours_left = (datetime.fromisoformat(end.replace("Z", "+00:00")) - now).total_seconds() / 3600
        if hours_left < 0 or hours_left > s["auction_hours"]:
            return no("auction not ending soon")
    else:
        price = money(listing.get("price"))
        created = listing.get("itemCreationDate")
        if created:
            age = now - datetime.fromisoformat(created.replace("Z", "+00:00"))
            if age > timedelta(hours=s["max_listing_age_hours"]):
                return no("listed too long ago")
    if not price:
        return no("no price shown")

    ship_in, ship_guess = ship_in_of(listing, s)
    cap = max_price(resale, ship_in, s, count)
    list_price = price
    offer = None
    if price > cap and not auction and "BEST_OFFER" in (listing.get("buyingOptions") or []):
        # sellers often take up to best_offer_discount off; alert if that would be cheap enough
        low = round(price * (1 - s["best_offer_discount"]), 2)
        if s["best_offer_discount"] > 0 and low <= cap:
            offer = price = low
    if price > cap:
        return no("over your max once shipping and tax are added")
    # For auctions the alert is "bid up to cap": profit is what you make at that bid.
    est = profit(resale, cap if auction else price, ship_in, s, count)
    return {
        "id": listing.get("itemId"), "url": listing.get("itemWebUrl"), "title": title,
        "item": it["name"], "kind": ("auction" if auction else "bin") + ("-lot" if count > 1 else "")
        + ("-typo" if kind == "typo" else ""),
        "condition": listing.get("condition") or cond, "price": round(list_price, 2),
        "offer": offer, "offer_pct": round(s["best_offer_discount"] * 100) if offer else None,
        "ship_in": round(ship_in, 2), "ship_guess": ship_guess,
        "landed": round(landed(price, ship_in, s), 2), "count": count,
        "resale": round(resale * count, 2), "per_piece": resale,
        "profit": round(est, 2), "profit_now": round(profit(resale, price, ship_in, s, count), 2),
        "max_price": round(cap, 2), "auction": auction, "ends": listing.get("itemEndDate"),
        "best_offer": "BEST_OFFER" in (listing.get("buyingOptions") or []),
        "seller": (listing.get("seller") or {}).get("username"),
    }


# ---------- eBay ----------

class Ebay:
    def __init__(self, client_id, client_secret):
        self.id = "".join(client_id.split())
        self.secret = "".join(client_secret.split())
        self.token = None
        self.got_at = 0.0
        self.ok = 0        # searches that worked, and that failed, since the last reset
        self.failed = 0
        self.last_problem = ""

    def _login(self):
        auth = base64.b64encode(f"{self.id}:{self.secret}".encode()).decode()
        r = requests.post(TOKEN_URL, timeout=30, headers={
            "Authorization": "Basic " + auth, "Content-Type": "application/x-www-form-urlencoded"},
            data={"grant_type": "client_credentials", "scope": "https://api.ebay.com/oauth/api_scope"})
        if r.status_code != 200:
            print(f"eBay login failed {r.status_code}: {r.text[:300]}", flush=True)
            sys.exit(1)
        self.token = r.json()["access_token"]
        self.got_at = time.time()

    def _get(self, url, params=None):
        if not self.token or time.time() - self.got_at > TOKEN_MAX_AGE:
            self._login()
        for attempt in range(3):
            CALLS["n"] += 1
            try:
                r = requests.get(url, params=params, timeout=30, headers={
                    "Authorization": "Bearer " + self.token, "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"})
            except requests.RequestException as e:
                print(f"  eBay error: {e}", flush=True)
                time.sleep(3)
                continue
            if r.status_code == 401:
                self._login()
                continue
            if r.status_code in (429, 500, 502, 503):
                time.sleep(2 + attempt * 5)
                continue
            return r
        return None

    def search(self, q, filters, sort, limit=100):
        params = {"q": q, "limit": str(limit), "filter": ",".join(filters), "sort": sort}
        r = self._get(SEARCH_URL, params)
        if r is None or r.status_code != 200:
            code = r.status_code if r is not None else "no response"
            body = r.text[:200] if r is not None else ""
            print(f"  search failed ({code}) for '{q}': {body}", flush=True)
            self.failed += 1
            self.last_problem = str(code)
            return []
        self.ok += 1
        try:
            return r.json().get("itemSummaries") or []
        except ValueError:
            return []


def build_searches(cfg):
    """One entry per eBay call we make on a schedule: (key, item, kind, query, every_n_rounds)."""
    s = cfg["settings"]
    out = []
    for it in cfg["items"]:
        if not it["sold"]:
            continue
        if not it.get("mixed"):  # mixed brand lots are only ever searched as lots
            out.append((f"{it['name']}|bin", it, "bin", it["query"], 1))
            out.append((f"{it['name']}|auction", it, "auction", it["query"], 3))
            for t in it["typos"]:
                out.append((f"{it['name']}|typo|{t}", it, "typo", t, 6))
        if it.get("lots"):
            out.append((f"{it['name']}|lot", it, "lot", it["query"] + " lot", 6))
    return out


def filters_for(it, kind, cfg, now):
    s = it["s"]
    top = max(it["sold"].values())
    if kind == "lot":
        cap = max_price(top * s["lot_piece_factor"], 0, s, s["max_lot_size"])
    else:
        cap = max_price(top, 0, s)  # before shipping; evaluate() rechecks with real shipping
    if kind != "auction" and s["best_offer_discount"] > 0:
        cap = cap / (1 - s["best_offer_discount"])  # Best Offer listings may be listed above the cap
    f = ["itemLocationCountry:US", "priceCurrency:USD", f"price:[..{max(cap, 1):.2f}]"]
    if len(it["sold"]) == 1:
        f.append("conditions:{NEW}" if "new" in it["sold"] else "conditions:{USED}")
    if kind == "auction":
        end_by = (now + timedelta(hours=s["auction_hours"])).strftime("%Y-%m-%dT%H:%M:%SZ")
        return f + ["buyingOptions:{AUCTION}", f"itemEndDate:[..{end_by}]"], "endingSoonest"
    if kind == "lot":
        return f + ["buyingOptions:{FIXED_PRICE|AUCTION}"], "newlyListed"
    return f + ["buyingOptions:{FIXED_PRICE}"], "newlyListed"


def round_seconds(searches, cfg):
    """How long one round should take so a day of rounds fits the call budget."""
    per_round = sum(1.0 / every for *_, every in searches)
    per_hour = cfg["settings"]["daily_call_budget"] / 24.0
    return max(60.0, per_round * 3600.0 / per_hour)


# ---------- alerts, feedback, log ----------

def message_for(d):
    head = ("PRICE DROP: " if d.get("was") else "") + f"${d['profit']:.0f} profit" \
        + (" if offer accepted" if d.get("offer") else "") + f": {d['item']}"
    what = f"Lot of {d['count']}" if d["count"] > 1 else "Single"
    lines = []
    if d.get("was"):
        lines.append(f"Price dropped from ${d['was']:.2f} to ${d['price']:.2f}. You were alerted on this one before.")
    if d["auction"]:
        lines.append(f"{what}, AUCTION, bid now ${d['price']:.2f}, ends {(d['ends'] or '')[11:16]} UTC")
        lines.append(f"Bid up to ${d['max_price']:.2f} to make ${d['profit']:.0f}")
    else:
        if d.get("offer"):
            lines.append(f"{what}, listed ${d['price']:.2f}. MAKE AN OFFER of about ${d['offer']:.2f} "
                         f"({d['offer_pct']}% off). Your max is ${d['max_price']:.2f}.")
            lines.append(f"Profit shown is if they accept ${d['offer']:.2f}; at the list price it would not clear your target.")
        else:
            lines.append(f"{what}, Buy It Now ${d['price']:.2f}" + (" (takes offers)" if d["best_offer"] else ""))
    lines.append(f"Shipping to you ${d['ship_in']:.2f}" + (" (guess)" if d["ship_guess"] else "")
                 + f", landed with tax ${d['landed']:.2f}")
    lines.append(f"Resale ${d['per_piece']:.0f}" + (f" each, ${d['resale']:.0f} total" if d["count"] > 1 else "")
                 + " (from your Terapeak sold price)")
    if "typo" in d["kind"]:
        lines.append("Found under a misspelled title")
    lines.append(f"Condition: {d['condition']}")
    lines.append(d["title"])
    return head, "\n".join(lines)


def comps_url(d):
    words = re.findall(r"[A-Za-z0-9']+", re.sub(r"\[.*?\]", " ", d["title"]))[:8]
    return "https://www.ebay.com/sch/i.html?_nkw=" + quote(" ".join(words)) + "&LH_Sold=1&LH_Complete=1"


def quiet_until(now, cfg):
    """If now falls in the quiet hours, return when they end (a UTC datetime); otherwise None.
    Hours are local to the timezone in settings, so 23 to 7 means 11 PM to 7 AM."""
    q = cfg["settings"].get("quiet_hours")
    if not q:
        return None
    tz = ZoneInfo(q.get("timezone", "America/Los_Angeles"))
    start, end = int(q["start"]), int(q["end"])
    local = now.astimezone(tz)
    h_ = local.hour
    inside = (start <= h_ or h_ < end) if start > end else (start <= h_ < end)
    if not inside:
        return None
    wake = local.replace(hour=end, minute=0, second=0, microsecond=0)
    if wake <= local:
        wake += timedelta(days=1)
    return wake.astimezone(timezone.utc)


def notify(topic, d, deliver_at=None):
    title, body = message_for(d)
    fb = NTFY + topic + "-fb"
    payload = {
        "topic": topic, "title": title, "message": body, "click": d["url"],
        "tags": ["rotating_light" if d["profit"] >= 50 else "moneybag"],
        "priority": 5 if d["profit"] >= 50 else 4,
        "actions": [
            {"action": "http", "label": "Bought", "url": fb, "body": f"bought {d['id']}", "clear": True},
            {"action": "http", "label": "Wrong", "url": fb, "body": f"wrong {d['id']}", "clear": True},
            {"action": "view", "label": "Sold comps", "url": comps_url(d)},
        ],
    }
    if deliver_at:  # ntfy holds the message and shows it on the phone at this time
        payload["delay"] = str(int(deliver_at.timestamp()))
    try:
        r = requests.post(NTFY, json=payload, timeout=20)
        if r.status_code >= 300:
            print(f"  ntfy failed ({r.status_code}): {r.text[:200]}", flush=True)
    except requests.RequestException as e:
        print(f"  ntfy error: {e}", flush=True)


def relist_key(d):
    """Seller plus title, so the same item relisted under a new listing number is recognised."""
    if not d.get("seller"):
        return None
    return d["seller"].strip().lower() + "|" + norm(d["title"]).strip()


def repeat_check(d, state):
    """Decide whether a deal that looks like an earlier alert should alert again.
    Returns (skip, was_price). A listing already alerted on, or the same seller and title relisted
    under a new number, alerts again only when its price fell by MIN_DROP or more. Auctions never repeat."""
    alerted = state.setdefault("alerted", {})
    relist = state.setdefault("relist", {})
    prev = alerted.get(d["id"])
    if prev is None:
        key = relist_key(d)
        prev = relist.get(key) if key else None
    if prev is None:
        return False, None
    if not d["auction"] and d["price"] <= prev["price"] - MIN_DROP:
        return False, prev["price"]
    return True, None


def remember_alert(d, state, ts):
    rec = {"price": d["price"], "t": ts}
    state.setdefault("alerted", {})[d["id"]] = rec
    key = relist_key(d)
    if key:
        state.setdefault("relist", {})[key] = dict(rec)


def send_note(topic, title, body, tags=("clipboard",), priority=3, click=None):
    """A plain phone message (daily check or a warning), not a deal alert."""
    payload = {"topic": topic, "title": title, "message": body, "tags": list(tags), "priority": priority}
    if click:
        payload["click"] = click
    try:
        r = requests.post(NTFY, json=payload, timeout=20)
        if r.status_code >= 300:
            print(f"  ntfy failed ({r.status_code}): {r.text[:200]}", flush=True)
    except requests.RequestException as e:
        print(f"  ntfy error: {e}", flush=True)


def read_alerts():
    if not ALERTS_PATH.exists():
        return []
    with ALERTS_PATH.open(newline="") as f:
        return list(csv.DictReader(f))


def write_alerts(rows):
    with ALERTS_PATH.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=ALERT_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def log_alert(d, now):
    rows = read_alerts()
    rows.append({"sent_at": now.strftime("%Y-%m-%d %H:%M"), "item": d["item"], "kind": d["kind"],
                 "listing_id": d["id"], "url": d["url"], "title": d["title"], "condition": d["condition"],
                 "price": d["price"], "offer_price": d.get("offer") or "", "ship_in": d["ship_in"], "landed": d["landed"],
                 "resale_est": d["resale"], "profit_est": d["profit"], "max_price": d["max_price"],
                 "count": d["count"],
                "notes": f"price drop from {d['was']:.2f}" if d.get("was") else ""})
    write_alerts(rows)


def deal_count(row, s):
    """How many deals an alert counts toward the weekly goal. A lot can count for more than one."""
    est = float(row.get("profit_est") or 0)
    n = int(row.get("count") or 1)
    return max(1, int(est // s["target_profit"])) if n > 1 else 1


def apply_feedback(messages, rows):
    """Record Bought / Wrong taps. messages are ntfy JSON events. Returns how many applied."""
    by_id = {r["listing_id"]: r for r in rows}
    n = 0
    for m in messages:
        if m.get("event") != "message":
            continue
        parts = (m.get("message") or "").strip().split(None, 1)
        if len(parts) != 2 or parts[0] not in ("bought", "wrong", "pass"):
            continue
        row = by_id.get(parts[1])
        if row is None:
            continue
        row["outcome"] = parts[0]
        row["outcome_at"] = datetime.fromtimestamp(m.get("time", time.time()), timezone.utc).strftime("%Y-%m-%d %H:%M")
        n += 1
    return n


def poll_feedback(topic, state):
    """Read new Bought / Wrong / Pass taps and record them. Returns how many were recorded."""
    since = state.get("fb_since", "24h")
    try:
        r = requests.get(f"{NTFY}{topic}-fb/json", params={"poll": "1", "since": since}, timeout=20)
    except requests.RequestException:
        return 0
    if r.status_code != 200:
        return 0
    msgs = [json.loads(line) for line in r.text.splitlines() if line.strip()]
    if not msgs:
        return 0
    rows = read_alerts()
    n = apply_feedback(msgs, rows)
    if n:
        write_alerts(rows)
    state["fb_since"] = msgs[-1].get("id", since)
    return n


def publish(state, why):
    """On GitHub, save alerts.csv, seen.json and state.json to the repo right now, so nothing is lost if
    this run is cancelled. Does nothing anywhere else. A failure is printed and the Hunt carries on."""
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("DRY_RUN") == "1":
        return False

    def git(*args):
        return subprocess.run(["git", *args], cwd=HERE, capture_output=True, text=True, timeout=90)

    try:
        git("config", "user.name", "deal-scanner")
        git("config", "user.email", "deal-scanner@users.noreply.github.com")
        git("add", "alerts.csv", "seen.json", "state.json")
        if git("diff", "--cached", "--quiet").returncode == 0:
            return True
        git("commit", "-m", f"Update alert log ({why})")
        for _ in range(3):
            pulled = git("pull", "--rebase", "--autostash", "--quiet")
            if pulled.returncode != 0:
                git("rebase", "--abort")
                print(f"  could not save to GitHub (pull): {pulled.stderr.strip()[:200]}", flush=True)
                return False
            pushed = git("push")
            if pushed.returncode == 0:
                return True
            time.sleep(2)
        print(f"  could not save to GitHub (push): {pushed.stderr.strip()[:200]}", flush=True)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"  could not save to GitHub: {e}", flush=True)
    return False


# ---------- main loop ----------

def load_json(path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


def save(seen, state):
    cutoff = time.time() - KEEP_DAYS * 86400
    seen = {k: v for k, v in seen.items() if v > cutoff}
    for name in ("alerted", "relist"):
        if name in state:
            state[name] = {k: v for k, v in state[name].items() if v["t"] > cutoff}
    SEEN_PATH.write_text(json.dumps(seen, indent=0, sort_keys=True))
    STATE_PATH.write_text(json.dumps(state, indent=1, sort_keys=True))
    return seen


def main():
    cfg = load_buylist()
    searches = build_searches(cfg)
    if not searches:
        print("No items have a sold price yet. Fill in sold: in buylist.yaml (see README).")
        out = os.environ.get("GITHUB_OUTPUT")
        if out:  # don't restart in a loop; the 2-hourly schedule checks again
            with open(out, "a") as f:
                f.write("restart=false\n")
        return
    dry = os.environ.get("DRY_RUN") == "1"
    once = os.environ.get("HUNT_ONCE") == "1"
    run_seconds = int(os.environ.get("HUNT_RUN_SECONDS", 5 * 3600 + 30 * 60))
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    ebay = Ebay(os.environ["EBAY_CLIENT_ID"], os.environ["EBAY_CLIENT_SECRET"])
    seen = load_json(SEEN_PATH, {})
    state = load_json(STATE_PATH, {})
    gap = round_seconds(searches, cfg)
    active = len({it["name"] for _, it, *_ in searches})
    print(f"{active} items active, {len(searches)} searches, one round every {gap:.0f}s", flush=True)

    import daily  # the daily phone check and the warnings
    started = time.time()
    rnd = 0
    alerts = 0
    counted = set()  # (day, item, listing) already counted for the daily check
    while once or time.time() - started < run_seconds:
        t0 = time.time()
        now = datetime.now(timezone.utc)
        found = {}
        ebay.ok = ebay.failed = 0
        for key, it, kind, q, every in searches:
            if rnd % every:
                continue
            filters, sort = filters_for(it, kind, cfg, now)
            for listing in ebay.search(q, filters, sort):
                iid = listing.get("itemId")
                if not iid:
                    continue
                known = iid in seen
                if known and iid not in state.get("alerted", {}):
                    continue  # alerted before prices were remembered, so nothing to compare
                why = []
                d = evaluate(listing, it, kind, cfg, now, why)
                if not known:
                    daily.count(state, cfg, it["name"], iid, why[0] if why else None, now, counted)
                if d:
                    skip, d["was"] = repeat_check(d, state)
                    if skip:
                        seen[iid] = now.timestamp()  # a relist or an unchanged price; don't look again
                        continue
                if d and (iid not in found or d["profit"] > found[iid]["profit"]):
                    found[iid] = d
        round_keys = set()
        for d in sorted(found.values(), key=lambda x: x["profit"], reverse=True):
            key = relist_key(d)
            if key and key in round_keys and not d.get("was"):
                seen[d["id"]] = now.timestamp()  # the same seller and title twice in one round
                continue
            if key:
                round_keys.add(key)
            title, body = message_for(d)
            wake = quiet_until(now, cfg)
            over = bool(wake and d["auction"] and d["ends"]
                        and datetime.fromisoformat(d["ends"].replace("Z", "+00:00")) <= wake)
            if dry:
                print(f"\n{title}\n{body}\n{d['url']}" + (f"\n[quiet hours: held until {wake:%H:%M} UTC]" if wake else ""), flush=True)
            elif over:
                print(f"  quiet hours: skipped auction that ends before you wake: {d['title'][:60]}", flush=True)
            else:
                if topic:
                    notify(topic, d, wake)
                log_alert(d, now)
            seen[d["id"]] = now.timestamp()
            remember_alert(d, state, now.timestamp())
            alerts += 1
        if found:
            seen = save(seen, state)  # written to disk right after alerting, so a cancelled run forgets nothing
            publish(state, "alert")   # and saved to GitHub, so a restart or a cancel keeps it
        if topic and not dry and poll_feedback(topic, state):
            seen = save(seen, state)
            publish(state, "tap")
        daily.after_round(state, cfg, ebay, now, topic, dry)
        rnd += 1
        if rnd % 10 == 0:
            seen = save(seen, state)
            print(f"round {rnd}: {alerts} alerts, {CALLS['n']} eBay calls", flush=True)
        if once:
            break
        # wait for the next round, checking for your taps every minute
        while True:
            left = gap - (time.time() - t0)
            if left <= 0 or time.time() - started >= run_seconds:
                break
            time.sleep(min(FEEDBACK_EVERY, left))
            if topic and not dry and poll_feedback(topic, state):
                seen = save(seen, state)
                publish(state, "tap")

    save(seen, state)
    print(f"done: {rnd} rounds, {alerts} alerts, {CALLS['n']} eBay calls", flush=True)


if __name__ == "__main__":
    main()
