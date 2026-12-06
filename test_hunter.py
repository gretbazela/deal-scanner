"""Offline checks for hunter.py. Run: python test_hunter.py"""

import copy
from datetime import datetime, timedelta, timezone

import hunter as h

NOW = datetime(2026, 11, 25, 18, 0, tzinfo=timezone.utc)
CFG = h.load_buylist()
S = CFG["settings"]


def item(name, sold):
    it = copy.deepcopy(next(i for i in CFG["items"] if i["name"] == name))
    it["sold"] = sold
    return it


def listing(title, price, ship=8.0, cond="Pre-owned", opts=("FIXED_PRICE",), age_h=2, bid=None, ends_h=None, fb=200):
    d = {"itemId": "v1|1|0", "itemWebUrl": "https://ebay.com/itm/1", "title": title,
         "price": {"value": str(price)}, "condition": cond, "buyingOptions": list(opts),
         "seller": {"feedbackScore": fb, "feedbackPercentage": "99.5"},
         "shippingOptions": [{"shippingCost": {"value": str(ship)}}] if ship is not None else [],
         "itemCreationDate": (NOW - timedelta(hours=age_h)).isoformat().replace("+00:00", "Z")}
    if bid is not None:
        d["currentBidPrice"] = {"value": str(bid)}
    if ends_h is not None:
        d["itemEndDate"] = (NOW + timedelta(hours=ends_h)).isoformat().replace("+00:00", "Z")
    return d


def test_math_round_trips():
    for r in (60, 100, 180):
        cap = h.max_price(r, 8, S)
        assert abs(h.profit(r, cap, 8, S) - S["target_profit"]) < 0.01


def test_low_value_items_cannot_qualify():
    # a $25 item can't make $20 even if free
    assert h.max_price(25, 8, S) < 0


def test_bin_deal_and_reject():
    it = item("Patagonia Retro-X jacket", {"used": 110})
    cap = h.max_price(110, 8, S)
    d = h.evaluate(listing("Patagonia Retro X Fleece Jacket Mens L", cap - 1), it, "bin", CFG, NOW)
    assert d and d["profit"] >= 20, d
    assert h.evaluate(listing("Patagonia Retro X Fleece Jacket Mens L", cap + 1), it, "bin", CFG, NOW) is None


def test_title_rules():
    it = item("Patagonia Retro-X jacket", {"used": 110})
    for bad in ("Patagonia Retro X Fleece Vest Mens", "Womens Patagonia Retro X Jacket",
                "Patagonia Retro X Jacket stained", "North Face like Patagonia Retro X jacket"):
        assert h.evaluate(listing(bad, 5), it, "bin", CFG, NOW) is None, bad


def test_condition_split():
    it = item("Patagonia Retro-X jacket", {"used": 110})  # no new price
    assert h.evaluate(listing("Patagonia Retro X Jacket NWT", 5, cond="New with tags"), it, "bin", CFG, NOW) is None
    it = item("Patagonia Retro-X jacket", {"used": 110, "new": 180})
    d = h.evaluate(listing("Patagonia Retro X Jacket NWT", 60, cond="New with tags"), it, "bin", CFG, NOW)
    assert d and d["per_piece"] == 180


def test_typo():
    it = item("Patagonia Retro-X jacket", {"used": 110})
    t = "Patagoina Retro X Fleece Jacket"
    assert h.evaluate(listing(t, 20), it, "bin", CFG, NOW) is None
    d = h.evaluate(listing(t, 20), it, "typo", CFG, NOW)
    assert d and "typo" in d["kind"]


def test_old_listing_and_bad_seller():
    it = item("Patagonia Retro-X jacket", {"used": 110})
    assert h.evaluate(listing("Patagonia Retro X Jacket", 20, age_h=100), it, "bin", CFG, NOW) is None
    assert h.evaluate(listing("Patagonia Retro X Jacket", 20, fb=1), it, "bin", CFG, NOW) is None


def test_auction_bid_up_to():
    it = item("Patagonia Retro-X jacket", {"used": 110})
    d = h.evaluate(listing("Patagonia Retro X Jacket", 15, opts=("AUCTION",), bid=15, ends_h=1), it, "auction", CFG, NOW)
    assert d and d["auction"] and abs(d["profit"] - 20) < 0.01 and d["profit_now"] > 20
    # ends too far out
    assert h.evaluate(listing("Patagonia Retro X Jacket", 15, opts=("AUCTION",), bid=15, ends_h=10), it, "auction", CFG, NOW) is None


def test_lot():
    it = item("Patagonia Better Sweater", {"used": 70})
    d = h.evaluate(listing("Lot of 4 Patagonia Better Sweater 1/4 Zip Mens", 60, ship=15), it, "lot", CFG, NOW)
    assert d and d["count"] == 4 and d["profit"] >= 20, d
    assert h.evaluate(listing("Lot Patagonia Better Sweater mixed", 60), it, "lot", CFG, NOW) is None


def test_feedback():
    rows = [{"listing_id": "v1|1|0"}, {"listing_id": "v1|2|0"}]
    n = h.apply_feedback([{"event": "message", "message": "bought v1|2|0", "time": 1795000000},
                          {"event": "open"}, {"event": "message", "message": "hello"}], rows)
    assert n == 1 and rows[1]["outcome"] == "bought" and "outcome" not in rows[0]


def test_searches_and_pacing():
    cfg = copy.deepcopy(CFG)
    for it in cfg["items"]:
        it["sold"] = {}
    assert h.build_searches(cfg) == []  # nothing on until sold prices are filled in
    for it in cfg["items"]:
        it["sold"] = {"used": 100}
    sr = h.build_searches(cfg)
    gap = h.round_seconds(sr, cfg)
    per_day = sum(1.0 / e for *_, e in sr) * 86400 / gap
    assert per_day <= S["daily_call_budget"] + 1, per_day
    f, sort = h.filters_for(cfg["items"][0], "bin", cfg, NOW)
    assert any(x.startswith("price:[..") for x in f) and "conditions:{USED}" in f


def test_group_costs_and_overrides():
    base = dict(CFG["settings"])
    groups = {"shorts": {"costs": {"buyer_shipping": 6.5, "postage_out": 7, "target_profit": 15}}}
    plain = {"name": "x"}
    assert h.costs_for(plain, groups, base) == base  # no group: unchanged
    it = {"name": "y", "group": "shorts"}
    s = h.costs_for(it, groups, base)
    assert s["buyer_shipping"] == 6.5 and s["target_profit"] == 15 and s["fee_rate"] == base["fee_rate"]
    it = {"name": "z", "group": "shorts", "costs": {"target_profit": 10}}
    assert h.costs_for(it, groups, base)["target_profit"] == 10  # the item beats its group


def test_bad_cost_names_are_caught():
    for it, groups in (({"name": "a", "costs": {"postage": 5}}, {}),
                       ({"name": "b", "group": "nope"}, {})):
        try:
            h.costs_for(it, groups, CFG["settings"])
        except ValueError:
            continue
        raise AssertionError("should have refused " + it["name"])


def test_cheaper_shipping_raises_the_max_price():
    s = dict(S)
    cheap = dict(S, buyer_shipping=6.5, postage_out=7.0, unknown_ship_in=7.0)
    assert h.max_price(60, 7, cheap) > h.max_price(60, 7, s)


def test_lot_as_one_parcel():
    s = dict(S)
    one_parcel = dict(S, lot_buyer_shipping=10.0, lot_postage_out=12.0)
    # without lot shipping, a lot of 6 pays shipping and the order fee six times
    assert h.net_total(40, 6, one_parcel) > h.net_total(40, 6, s)
    # a single pair is unaffected by lot settings
    assert h.net_total(40, 1, one_parcel) == h.net_total(40, 1, s)
    cap = h.max_price(40, 7, one_parcel, 6)
    assert abs(h.profit(40, cap, 7, one_parcel, 6) - one_parcel["target_profit"]) < 0.01


def test_item_costs_reach_the_alert_math():
    it = item("Patagonia Retro-X jacket", {"used": 110})
    it["s"] = dict(it["s"], target_profit=5)
    cap_low = h.max_price(110, 8, it["s"])
    d = h.evaluate(listing("Patagonia Retro X Fleece Jacket Mens L", cap_low - 1), it, "bin", CFG, NOW)
    assert d and abs(d["max_price"] - cap_low) < 0.01  # uses the item's $5 target, not the global $20


def test_real_buylist_costs():
    shorts = [i for i in CFG["items"] if i.get("group") == "shorts"]
    assert shorts and all(i["s"]["target_profit"] == 15 and i["s"]["postage_out"] == 7 for i in shorts)
    others = [i for i in CFG["items"] if i.get("group") != "shorts"]
    assert others and all(i["s"]["target_profit"] == 20 and i["s"]["postage_out"] == 10 for i in others)
    assert not any("stussy" in i["name"].lower() for i in CFG["items"])  # cut: only 9 sold in 90 days


def test_eric_emanuel_new_uses_terapeak_price_and_shorts_costs():
    it = next(i for i in CFG["items"] if i["name"] == "Eric Emanuel shorts")
    assert it["sold"] == {"used": 35.0, "new": 68.0}
    cap = h.max_price(68, 7, it["s"])
    assert 27 < cap < 30, cap  # about $28 before shipping and tax at a $15 target
    d = h.evaluate(listing("Eric Emanuel EE Basic Shorts Mens L NWT", cap - 1, ship=7, cond="New with tags"), it, "bin", CFG, NOW)
    assert d and d["profit"] >= 15
    assert h.evaluate(listing("Eric Emanuel EE Basic Shorts Mens L NWT", cap + 1, ship=7, cond="New with tags"), it, "bin", CFG, NOW) is None


def mixed_cfg(prices):
    """A copy of the real buy list where only the named shorts brands have prices."""
    cfg = copy.deepcopy(CFG)
    for it in cfg["items"]:
        it["sold"] = dict(prices.get(it["name"], {})) if it.get("group") == "shorts" else it["sold"]
    h.link_mixed(cfg["items"])
    return cfg, next(i for i in cfg["items"] if i.get("mixed"))


def test_mixed_lot_uses_the_lowest_named_brand():
    cfg, mx = mixed_cfg({"Birdwell board shorts": {"used": 35}, "Vintage Patagonia Baggies": {"used": 37}})
    assert mx["sold"] == {"used": 37.0}
    d = h.evaluate(listing("Lot of 8 men's vintage board shorts Patagonia Birdwell", 60, ship=15), mx, "lot", cfg, NOW)
    assert d and d["count"] == 8 and d["per_piece"] == round(35 * 0.9 * mx["s"]["lot_piece_factor"], 2), d  # lowest of the two, less the 10% mixed lot haircut


def test_mixed_lot_needs_every_named_brand_priced():
    cfg, mx = mixed_cfg({"Birdwell board shorts": {"used": 35}})
    # Patagonia is named but has no price yet: not valued, so no alert
    assert h.evaluate(listing("Lot of 8 men's board shorts Patagonia Birdwell", 20, ship=15), mx, "lot", cfg, NOW) is None
    # no brand named at all: not valued either
    assert h.evaluate(listing("Lot of 8 men's board shorts surf", 20, ship=15), mx, "lot", cfg, NOW) is None
    assert h.evaluate(listing("Lot of 8 men's Birdwell board shorts", 30, ship=15), mx, "lot", cfg, NOW)
    # real titles are messy: "Men" not "Men's", "Short" not "Shorts"
    assert h.evaluate(listing("Birdwell Short Lot, 3 Pair, Men 36", 10, ship=10), mx, "lot", cfg, NOW)
    assert h.evaluate(listing("Lot of 3 Mens Birdwell Shorts", 10, ship=10), mx, "lot", cfg, NOW)
    assert h.evaluate(listing("Birdwell Short Sleeve Shirt Lot of 3", 20, ship=10), mx, "lot", cfg, NOW) is None


def test_mixed_lot_only_searched_as_lots():
    cfg, mx = mixed_cfg({"Birdwell board shorts": {"used": 35}})
    kinds = {k for key, it, k, *_ in h.build_searches(cfg) if it is mx}
    assert kinds == {"lot"}


def test_every_shorts_brand_watches_lots():
    shorts = [i for i in CFG["items"] if i.get("group") == "shorts" and not i.get("mixed")]
    assert shorts and all(i.get("lots") and i.get("brand") for i in shorts)


def test_best_offer_alerts_when_the_offer_would_work():
    it = item("Patagonia Retro-X jacket", {"used": 110})
    it["s"] = dict(it["s"], best_offer_discount=0.20)
    cap = h.max_price(110, 8, it["s"])
    listed = round(cap * 1.15, 2)  # over the max, but 20% off gets it under
    bo = h.evaluate(listing("Patagonia Retro X Fleece Jacket Mens L", listed, opts=("FIXED_PRICE", "BEST_OFFER")), it, "bin", CFG, NOW)
    assert bo and bo["offer"] == round(listed * 0.8, 2) and bo["price"] == listed and bo["profit"] >= 20, bo
    title, body = h.message_for(bo)
    assert "if offer accepted" in title and "MAKE AN OFFER" in body
    # same price without Best Offer: no alert
    assert h.evaluate(listing("Patagonia Retro X Fleece Jacket Mens L", listed), it, "bin", CFG, NOW) is None
    # too expensive even at 20% off
    assert h.evaluate(listing("Patagonia Retro X Fleece Jacket Mens L", cap * 1.4, opts=("FIXED_PRICE", "BEST_OFFER")), it, "bin", CFG, NOW) is None
    # under the max already: a normal alert, no offer needed
    plain = h.evaluate(listing("Patagonia Retro X Fleece Jacket Mens L", cap - 1, opts=("FIXED_PRICE", "BEST_OFFER")), it, "bin", CFG, NOW)
    assert plain and plain["offer"] is None


def test_best_offer_can_be_switched_off():
    it = item("Patagonia Retro-X jacket", {"used": 110})
    it["s"] = dict(it["s"], best_offer_discount=0)
    cap = h.max_price(110, 8, it["s"])
    assert h.evaluate(listing("Patagonia Retro X Fleece Jacket Mens L", cap * 1.15, opts=("FIXED_PRICE", "BEST_OFFER")), it, "bin", CFG, NOW) is None


def test_best_offer_widens_the_search_price_cap():
    it = item("Patagonia Retro-X jacket", {"used": 110})
    it["s"] = dict(it["s"], best_offer_discount=0)
    base = [x for x in h.filters_for(it, "bin", CFG, NOW)[0] if x.startswith("price:")][0]
    it["s"] = dict(it["s"], best_offer_discount=0.20)
    wide = [x for x in h.filters_for(it, "bin", CFG, NOW)[0] if x.startswith("price:")][0]
    assert float(wide[9:-1]) > float(base[9:-1])


def test_best_offer_applies_to_every_item():
    assert CFG["items"] and all(i["s"]["best_offer_discount"] == 0.10 for i in CFG["items"])


def test_shorts_lots_charge_buyers_15():
    assert all(i["s"]["lot_buyer_shipping"] == 15 and i["s"]["lot_postage_out"] == 25
               for i in CFG["items"] if i.get("group") == "shorts")


def test_mixed_lot_haircut_and_small_lot_labels():
    cfg, mx = mixed_cfg({"Birdwell board shorts": {"used": 35}})
    assert mx["s"]["mixed_lot_factor"] == 0.9
    d = h.evaluate(listing("Lot of 4 Birdwell board shorts mens", 20, ship=15), mx, "lot", cfg, NOW)
    assert d["per_piece"] == round(round(35 * 0.9, 2) * mx["s"]["lot_piece_factor"], 2)
    # a lot of 2 pays its two single labels ($14), not the $25 box
    s = mx["s"]
    two = h.net_total(30, 2, s)
    gross = 60.0 + 13.0  # the buyer pays two single shipping charges ($13), which is under the $15 lot charge
    assert abs(two - (gross - (s["fee_rate"] + s["promo_rate"]) * gross - s["fee_fixed"] - 14)) < 0.01
    # a lot of 6 pays the $25 box
    six = h.net_total(30, 6, s)
    gross = 180.0 + 15.0  # the buyer pays the $15 lot charge
    assert abs(six - (gross - (s["fee_rate"] + s["promo_rate"]) * gross - s["fee_fixed"] - 25)) < 0.01


def test_quiet_hours_hold_alerts_until_7am_pacific():
    cfg = {"settings": {"quiet_hours": {"start": 23, "end": 7, "timezone": "America/Los_Angeles"}}}
    from datetime import datetime, timezone
    # 9:39 PM Pacific on Nov 24 is awake time
    assert h.quiet_until(datetime(2026, 11, 25, 5, 39, tzinfo=timezone.utc), cfg) is None
    # 11:30 PM Pacific: held until 7 AM Pacific the next morning (15:00 UTC in winter)
    w = h.quiet_until(datetime(2026, 11, 25, 7, 30, tzinfo=timezone.utc), cfg)
    assert w == datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)
    # 2 AM Pacific: held until 7 AM the same morning
    w = h.quiet_until(datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc), cfg)
    assert w == datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)
    # 6:30 AM Pacific is still quiet
    assert h.quiet_until(datetime(2026, 11, 25, 14, 30, tzinfo=timezone.utc), cfg) == datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)
    # 7 AM exactly is awake again
    assert h.quiet_until(datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc), cfg) is None
    # turned off when the setting is missing
    assert h.quiet_until(datetime(2026, 11, 25, 10, 0, tzinfo=timezone.utc), {"settings": {}}) is None


def test_quiet_hours_are_set_for_gretchen():
    assert CFG["settings"]["quiet_hours"] == {"start": 23, "end": 7, "timezone": "America/Los_Angeles"}


def test_flaw_and_flaws_are_skipped():
    it = item("Patagonia Retro-X jacket", {"used": 110})
    assert h.evaluate(listing("Patagonia Retro X Fleece Jacket Mens L", 20), it, "bin", CFG, NOW) is not None
    for word in ("flaw", "flaws", "flawed"):
        assert h.evaluate(listing(f"Patagonia Retro X Fleece Jacket Mens L {word}", 20), it, "bin", CFG, NOW) is None
    # "flawless" is a good sign, so it still alerts
    assert h.evaluate(listing("Patagonia Retro X Fleece Jacket Mens L flawless", 20), it, "bin", CFG, NOW) is not None


def test_skip_reasons_are_reported():
    it = item("Patagonia Retro-X jacket", {"used": 110})
    why = []
    assert h.evaluate(listing("Patagonia Retro X Fleece Vest Mens", 5), it, "bin", CFG, NOW, why) is None
    assert why == ['skip word "vest"'], why
    why = []
    assert h.evaluate(listing("Patagonia Retro X Fleece Jacket Mens L", 500), it, "bin", CFG, NOW, why) is None
    assert why[0].startswith("over your max"), why
    why = []
    assert h.evaluate(listing("Patagonia Retro X Fleece Jacket NWT", 5, cond="New with tags"), it, "bin", CFG, NOW, why) is None
    assert "you only priced used" in why[0], why
    why = []
    assert h.evaluate(listing("Patagonia Retro X Fleece Jacket Mens L", 20), it, "bin", CFG, NOW, why)
    assert why == []


def _rows(n, item, outcome="", landed="50", cond="Pre-owned"):
    return [{"sent_at": "2026-11-25 10:00", "item": item, "kind": "bin", "condition": cond, "landed": landed,
             "profit_est": "25", "count": "1", "outcome": outcome} for _ in range(n)]


def test_daily_summary_pace_and_actions():
    import daily
    now = datetime(2026, 11, 28, 17, 0, tzinfo=timezone.utc)  # Friday 9 AM Pacific
    text = h.BUYLIST_PATH.read_text()
    title, body = daily.build_summary(_rows(5, "RRL jeans"), {}, CFG, now, text)
    assert "5 of 50" in title and "Need 45 more" in body and "WHAT TO DO" in body
    # a price note that says draft is flagged, and one dated long ago is flagged as old
    _, body = daily.build_summary(_rows(5, "RRL jeans"), {}, CFG, now, text.replace("Terapeak", "draft"))
    assert "draft asking prices" in body
    _, body = daily.build_summary(_rows(5, "RRL jeans"), {}, CFG, now, text.replace("11/24/2026", "06/01/2026"))
    assert "checked over 90 days ago" in body
    # every price is a Terapeak price now, so mark one as a draft to check that drafts are flagged
    drafted = text.replace("sold: {used: 120, new: 210}  # Terapeak 11/24/2026: lower of average less 10% and median",
                           "sold: {used: 120, new: 210}  # draft: asking price", 1)
    assert drafted != text
    _, body2 = daily.build_summary(_rows(5, "RRL jeans"), {}, CFG, now, drafted)
    assert "draft asking prices" in body2  # unconfirmed prices are flagged


def test_daily_counts_once_and_prunes():
    import daily
    now = datetime(2026, 11, 28, 17, 0, tzinfo=timezone.utc)
    state, seen = {}, set()
    for _ in range(3):
        daily.count(state, CFG, "RRL jeans", "v1|9|0", 'skip word "polo"', now, seen)
    day = daily.day_of(now, CFG)
    assert state["stats"][day]["RRL jeans"]["checked"] == 1
    state["stats"]["2020-01-01"] = {}
    daily.prune(state, CFG, now)
    assert "2020-01-01" not in state["stats"] and day in state["stats"]


def test_patterns_are_suggestions_about_skipped_groups():
    import daily
    now = datetime(2026, 11, 28, 17, 0, tzinfo=timezone.utc)
    rows = _rows(10, "Barbour Bedale") + _rows(10, "RRL jeans", outcome="bought") + _rows(2, "RRL jeans")
    lines = daily.patterns(rows, now=now)
    assert any("Barbour Bedale" in x and "bought none" in x for x in lines), lines
    assert not any("RRL jeans" in x for x in lines)
    assert daily.patterns(_rows(5, "Barbour Bedale"), now=now) == []  # too few alerts to say anything


def test_ebay_failure_warning_says_what_to_do():
    import daily
    title, body = daily.ebay_warning("429")
    assert "WHAT TO DO" in body and "limit" in body


def _deal(price, iid="v1|1|0", seller="shopper", title="Patagonia Retro X Fleece Jacket Mens L", cond="Pre-owned"):
    it = item("Patagonia Retro-X jacket", {"used": 110})
    l = listing(title, price)
    l["itemId"] = iid
    l["seller"]["username"] = seller
    return h.evaluate(l, it, "bin", CFG, NOW)


def test_price_drop_alerts_again_but_same_price_does_not():
    state = {}
    d1 = _deal(40)
    assert h.repeat_check(d1, state) == (False, None)  # first time
    h.remember_alert(d1, state, NOW.timestamp())
    assert h.repeat_check(_deal(40), state) == (True, None)      # same listing, same price
    assert h.repeat_check(_deal(39), state) == (True, None)      # dropped by less than $2
    skip, was = h.repeat_check(_deal(35), state)                 # dropped by $5
    assert (skip, was) == (False, 40.0)
    d2 = _deal(35)
    d2["was"] = was
    head, body = h.message_for(d2)
    assert head.startswith("PRICE DROP:") and "dropped from $40.00 to $35.00" in body
    h.remember_alert(d2, state, NOW.timestamp())
    assert h.repeat_check(_deal(35), state) == (True, None)      # the new price is now the one to beat
    assert h.repeat_check(_deal(30), state)[0] is False          # and a further drop alerts again


def test_relist_with_same_seller_and_title_is_skipped_unless_cheaper():
    state = {}
    first = _deal(40, iid="v1|1|0")
    h.remember_alert(first, state, NOW.timestamp())
    assert h.repeat_check(_deal(40, iid="v1|2|0"), state) == (True, None)          # relisted, same price
    assert h.repeat_check(_deal(40, iid="v1|2|0", seller="someone else"), state) == (False, None)
    assert h.repeat_check(_deal(40, iid="v1|2|0", title="Patagonia Retro X Fleece Jacket Mens XL"), state) == (False, None)
    skip, was = h.repeat_check(_deal(30, iid="v1|2|0"), state)                   # relisted for $10 less
    assert (skip, was) == (False, 40.0)


def test_auctions_do_not_repeat():
    it = item("Patagonia Retro-X jacket", {"used": 110})
    l = listing("Patagonia Retro X Fleece Jacket Mens L", 5, opts=("AUCTION",), bid=5, ends_h=1)
    d = h.evaluate(l, it, "auction", CFG, NOW)
    assert d and d["auction"]
    state = {}
    h.remember_alert(d, state, NOW.timestamp())
    assert h.repeat_check(d, state) == (True, None)


def test_memory_expires_and_is_saved(tmp_path=None):
    import tempfile
    from pathlib import Path
    state = {}
    d = _deal(40)
    h.remember_alert(d, state, NOW.timestamp() - 30 * 86400)  # older than 3 weeks
    h.remember_alert(_deal(40, iid="v1|9|0", seller="other"), state, time_now())
    old_seen, old_state = h.SEEN_PATH, h.STATE_PATH
    with tempfile.TemporaryDirectory() as t:
        h.SEEN_PATH, h.STATE_PATH = Path(t) / "seen.json", Path(t) / "state.json"
        try:
            h.save({"v1|9|0": time_now()}, state)
            saved = __import__("json").loads(h.STATE_PATH.read_text())
        finally:
            h.SEEN_PATH, h.STATE_PATH = old_seen, old_state
    assert list(saved["alerted"]) == ["v1|9|0"] and len(saved["relist"]) == 1


def time_now():
    import time
    return time.time()


def test_feedback_polling_counts_taps_and_publish_is_off_outside_github():
    import tempfile
    from pathlib import Path
    old = h.ALERTS_PATH
    with tempfile.TemporaryDirectory() as t:
        h.ALERTS_PATH = Path(t) / "alerts.csv"
        try:
            h.write_alerts([{"listing_id": "v1|7|0", "item": "x"}])

            class R:
                status_code = 200
                text = '{"event":"message","id":"m1","time":1795000000,"message":"wrong v1|7|0"}\n'
            real = h.requests.get
            h.requests.get = lambda *a, **k: R()
            try:
                state = {}
                assert h.poll_feedback("topic", state) == 1
                assert state["fb_since"] == "m1"
            finally:
                h.requests.get = real
            assert h.read_alerts()[0]["outcome"] == "wrong"
        finally:
            h.ALERTS_PATH = old
    os_env = __import__("os").environ
    os_env.pop("GITHUB_ACTIONS", None)
    assert h.publish({}, "test") is False  # does nothing off GitHub


def real(name):
    return next(i for i in CFG["items"] if i["name"] == name)


def test_short_sleeve_is_not_shorts():
    tn = h.norm("OP Ocean Pacific Short Sleeve Button Shirt Men's L Corduroy")
    assert not h.squashed_has(tn, "shorts")
    assert h.squashed_has(h.norm("Patagonia RetroX Fleece Jacket"), "retro")  # joined words still count
    it = real("Mixed brand shorts lots")
    assert h.title_problem(h.norm("Lot of 3 Birdwell Short Sleeve Shirts"), it, CFG)


def test_kids_and_women_block_catches_plurals_and_possessives():
    it = real("Patagonia Down Sweater")
    for bad in ("Patagonia Down Sweater Kids's XXL Blue", "Patagonia Down Sweater Toddlers 3T",
                "Patagonia Boy Down Sweater Jacket XL 14", "Patagonia Woman's Down Sweater",
                "Patagonia Kid's Down Sweater", "Patagonia Down Sweater (Arc'teryx Style)"):
        assert h.title_problem(h.norm(bad), it, CFG), bad
    assert h.title_problem(h.norm("Patagonia Down Sweater Jacket Mens L Black"), it, CFG) is None


def test_this_weeks_wrong_kinds_of_items_are_skipped():
    bad = {
        "North Face Nuptse": ["The North Face Nuptse 700 Down Puffer Winter Snow Booties Green Men's 9",
                              "The North Face Nuptse Crossbody  Bag - Brown Black Puffer Purse",
                              "North Face 700 Down Puffer Nuptse Booties 10-11.5 Large Insulated Tent Slippers"],
        "Vintage Ocean Pacific corduroy shorts": ["OP Ocean Pacific Men's 38 Swim Trunks Board Shorts Drawstring vintage",
                                                  "Ocean Pacific Cargo Shorts Mens 34 Wheat Tan Cotton VTG y2k",
                                                  "VINTAGE OP Ocean Pacific Mens Size 2XL Plaid Short Sleeve Shirt"],
        "Vilebrequin swim shorts": ["Set of Two (2) VILEBREQUIN SWIM DRAWSTRING BAGS FOR TRUNKS/SUITS"],
        "Girbaud jeans": ["MARITHE + FRANCOIS GIRBAUD Jeans Black Long Sleeve Graphic T Shirt XXXL"],
        "Barbour Beaufort": ["BARBOUR - WAX COTTON HOOD - NAVY - NEW OLD STOCK - FOR BEAUFORT, BEDALE, ETC"],
        "RRL jackets": ["RRL Ralph Lauren Blazer Mens 50R Gray 100% Wool Suit Jacket Sport Coat",
                        "Vintage 80s Woolrich Navajo Southwestern Jacket Medium Made In The USA RRL"],
        "RRL shirts": ["John Varvatos Men's Black Gray Plaid Flannel Shirt Medium M (RRL Style)",
                       "RRL Western Graphic Logo Crewneck T-Shirt Green XL Cotton Hemp Jersey"],
    }
    for name, titles in bad.items():
        for t in titles:
            assert h.title_problem(h.norm(t), real(name), CFG), (name, t)
    good = {
        "North Face Nuptse": "The North Face 1996 Retro Nuptse Down Puffer Jacket Black Mens L",
        "Vintage Ocean Pacific corduroy shorts": "Vintage Ocean Pacific OP Corduroy Shorts 40 Tan Surf",
        "Barbour Beaufort": "Barbour Beaufort Men's Waxed Jacket Size 38 Blue Made In England",
        "RRL jackets": "RRL Ralph Lauren Striped Twill Utility Jacket Brown Size M",
        "RRL shirts": "RRL Double RL Ralph Lauren Plaid Madras Button Shirt Workwear XS",
        "Girbaud jeans": "Vintage Marithe Francois Girbaud Baggy Jeans 34x32",
    }
    for name, t in good.items():
        assert h.title_problem(h.norm(t), real(name), CFG) is None, (name, t)


def test_mixed_lot_needs_the_brands_own_words():
    mx = real("Mixed brand shorts lots")
    # Ocean Pacific is priced as corduroy shorts only, so a lot of OP swim trunks is not valued
    assert h.evaluate(listing("Lot of 2 Mens Ocean Pacific Swim Trunks Shorts S Green Red", 10, ship=7), mx, "lot", CFG, NOW) is None
    assert h.evaluate(listing("Lot of 2 Mens Ocean Pacific Corduroy Shorts 34", 10, ship=7), mx, "lot", CFG, NOW)


if __name__ == "__main__":
    n = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            n += 1
            print("ok", name)
    print(f"{n} passed")
