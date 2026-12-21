"""
Stock prediction (statistical forecasting - deterministic, NO random numbers).

For every product:
 1. Build a daily sales series from the saved bills (last PRED_HISTORY_DAYS days, completed days only).
    Days when the shelf was empty (inventory snapshot = 0 and nothing sold) are skipped, because
    "no sales" on those days means "nothing to sell", not "no demand".
 2. Weekday pattern: if >= 28 days exist, each weekday gets an index (e.g. Saturday 1.3x). Otherwise 1.0.
 3. Level: exponential smoothing (alpha 0.3) of the weekday-adjusted series = recent-weighted average.
 4. Trend: last 7 days vs the 7 days before, damped by 50% and limited to 0.5x-2x (needs >= 14 days).
 5. Forecast for each future day = level x trend x weekday index.
 6. Safety stock = z x sigma x sqrt(lead time); sigma = typical daily forecast error measured on history.
 7. Reorder point = forecast demand over the lead time + safety stock.
 8. Order-up-to level = forecast demand over (lead time + cover days) + safety stock.
 9. Recommended order = order-up-to level - usable stock (stock minus units that would expire unsold, FEFO).
10. Fast/slow = Pareto on units sold: products making the first 70% of units are fast, the last 5% slow.
"""
import datetime as dt
import math
from collections import defaultdict

from django.conf import settings

ALPHA = 0.3
FAST_SHARE = 0.70
SLOW_SHARE = 0.95
EXPIRY_HORIZON_DAYS = 90
FORECAST_DAYS = 400


def _wd_indices(dates, values):
    """Weekday multipliers (mean 1.0). Only used with >= 28 days of data."""
    if len(values) < 28 or sum(values) <= 0:
        return [1.0] * 7
    overall = sum(values) / len(values)
    sums, n = [0.0] * 7, [0] * 7
    for d, v in zip(dates, values):
        sums[d.weekday()] += v
        n[d.weekday()] += 1
    idx = [min(1.5, max(0.5, (sums[i] / n[i]) / overall)) if n[i] else 1.0 for i in range(7)]
    m = sum(idx) / 7
    return [x / m for x in idx]


def _ses(values):
    """Exponential smoothing. Returns (final level, list of one-step-ahead forecasts)."""
    if not values:
        return 0.0, []
    level = sum(values[:min(7, len(values))]) / min(7, len(values))
    fcs = []
    for x in values:
        fcs.append(level)
        level = ALPHA * x + (1 - ALPHA) * level
    return level, fcs


def forecast_series(dates, values, today, horizon=FORECAST_DAYS):
    """
    dates/values: the AVAILABLE (in-stock, completed) days and their unit sales.
    Returns dict with level, trend, wd indices, daily forecast list (starting today), sigma, wape.
    """
    idx = _wd_indices(dates, values)
    adj = [v / idx[d.weekday()] for d, v in zip(dates, values)]
    level, fcs = _ses(adj)
    trend = 1.0
    if len(adj) >= 14:
        recent, prior = sum(adj[-7:]) / 7, sum(adj[-14:-7]) / 7
        if prior > 0:
            f = min(2.0, max(0.5, recent / prior))
            trend = 1 + 0.5 * (f - 1)
    errs = [v - fc * idx[d.weekday()] for d, v, fc in zip(dates, values, fcs)]
    n_err = len(errs)
    if n_err >= 8:
        sigma = math.sqrt(sum(e * e for e in errs) / n_err)
    elif n_err >= 2:
        m = sum(values) / n_err
        sigma = math.sqrt(sum((v - m) ** 2 for v in values) / (n_err - 1))
    else:
        sigma = 0.0
    total = sum(values)
    wape = (sum(abs(e) for e in errs[-14:]) / max(1e-9, sum(values[-14:]))) if n_err >= 8 and sum(values[-14:]) > 0 else None
    daily = [max(0.0, level * trend * idx[(today + dt.timedelta(days=i)).weekday()]) for i in range(horizon)]
    return {"level": level, "trend": trend, "idx": idx, "daily": daily, "sigma": sigma, "wape": wape,
            "total": total, "weekday_pattern": len(values) >= 28 and idx != [1.0] * 7}


def expiry_risk(batches, daily, today):
    """Units that (by the forecast, selling oldest first) will not be sold before they expire. Expired units count fully."""
    risk, cum = 0, 0
    rows = sorted([b for b in batches if b.get("qty", 0) > 0], key=lambda b: b.get("exp") or "9999-99-99")
    for b in rows:
        q, exp = b["qty"], b.get("exp")
        if not exp:
            cum += q
            continue
        try:
            d = dt.date.fromisoformat(exp[:10])
        except ValueError:
            cum += q
            continue
        left = (d - today).days
        if left < 0:
            risk += q          # already expired: not sellable, and does not use up demand
            continue
        if left > EXPIRY_HORIZON_DAYS:
            cum += q
            continue
        sellable = sum(daily[:left])           # demand before the expiry day
        avail = max(0.0, sellable - cum)
        risk += int(math.ceil(max(0.0, q - avail)))
        cum += q
    return min(risk, sum(max(0, b.get("qty", 0)) for b in batches))


def days_until(daily, stock):
    """Days (fractional) until cumulative forecast demand reaches `stock`. None = never within the forecast."""
    if stock <= 0:
        return 0.0
    cum = 0.0
    for i, d in enumerate(daily):
        if cum + d >= stock:
            return i + ((stock - cum) / d if d > 0 else 0)
        cum += d
    return None


def run_prediction(products, sales, snapshots, today, lead_time=None, cover_days=None, history_days=None, z=None):
    """
    products : list of dicts {id, name, category, stock, reorder_level, batches}
    sales    : {product_id: {date: units}}   (net sales from saved bills)
    snapshots: {product_id: {date: stock}}
    """
    L = int(lead_time if lead_time is not None else settings.PRED_LEAD_TIME_DAYS)
    R = int(cover_days if cover_days is not None else settings.PRED_COVER_DAYS)
    H = int(history_days if history_days is not None else settings.PRED_HISTORY_DAYS)
    Z = float(z if z is not None else settings.PRED_SERVICE_Z)

    all_dates = [d for s in sales.values() for d in s]
    result = {"parameters": {"lead_time_days": L, "cover_days": R, "history_days": H, "service_z": Z,
                             "service_level_pct": 95 if abs(Z - 1.65) < 0.01 else None},
              "generated_for": str(today), "history": {}, "summary": {}, "products": [], "logic": logic_text(L, R, H, Z)}
    if not all_dates:
        result["history"] = {"days": 0, "start": None, "end": None}
        result["products"] = [{"id": p["id"], "name": p["name"], "category": p.get("category", ""), "stock": p["stock"],
                               "status": "no_data", "classification": "no_sales", "recommended_qty": 0,
                               "explanation": ["No sales have been recorded yet, so nothing can be predicted. Make or import bills first."]}
                              for p in products]
        result["summary"] = {"products": len(products), "fast": 0, "medium": 0, "slow": 0, "no_sales": len(products), "reorder_now": 0, "low_soon": 0, "total_recommended_units": 0}
        return result

    first = min(all_dates)
    end = today - dt.timedelta(days=1)
    if first > end:                 # all sales are from today: use today as a single (partial) day
        end = today
    start = max(first, end - dt.timedelta(days=H - 1))
    span = [start + dt.timedelta(days=i) for i in range((end - start).days + 1)]
    result["history"] = {"start": str(start), "end": str(end), "days": len(span),
                         "note": "Today is treated as an incomplete day and left out of the history" if end < today else "Only today's sales exist so far, so confidence is low"}

    rows = []
    for p in products:
        sold = sales.get(p["id"], {})
        snap = snapshots.get(p["id"], {})
        avail = [d for d in span if not (snap.get(d) == 0 and sold.get(d, 0) == 0)]
        if not avail:
            avail = span
        vals = [float(sold.get(d, 0)) for d in avail]
        units = sum(sold.get(d, 0) for d in span)
        sale_days = sum(1 for d in span if sold.get(d, 0) > 0)
        f = forecast_series(avail, vals, today)
        last7 = [sold.get(d, 0) for d in span[-7:]]
        rows.append({"p": p, "f": f, "units": units, "sale_days": sale_days, "avail_days": len(avail),
                     "skipped": len(span) - len(avail), "recent7": sum(last7) / max(1, len(last7)),
                     "avg": units / max(1, len(avail))})

    # ---- fast / slow classification (Pareto on units sold)
    total_units = sum(r["units"] for r in rows)
    running = 0.0
    for r in sorted(rows, key=lambda r: (-r["units"], r["p"]["name"])):
        if r["units"] <= 0 or total_units <= 0:
            r["cls"] = "no_sales"
            continue
        before = running / total_units
        running += r["units"]
        r["cls"] = "fast" if before < FAST_SHARE else ("medium" if before < SLOW_SHARE else "slow")

    out = []
    for r in rows:
        p, f = r["p"], r["f"]
        daily = f["daily"]
        stock = max(0, int(p["stock"]))
        risk = expiry_risk(p.get("batches") or [], daily, today)
        usable = max(0, stock - risk)
        ss = Z * f["sigma"] * math.sqrt(L)
        fc_L = sum(daily[:L])
        rop = fc_L + ss
        target = sum(daily[:L + R]) + ss
        d_left = days_until(daily, usable)
        base = f["level"]
        has_demand = r["units"] > 0 and base > 0.0005
        status, qty, order_in = "ok", 0, None
        min_level = int(p.get("reorder_level") or 0)
        if not has_demand:
            status = "no_sales"
        elif usable <= 0:
            status = "out_of_stock"
        elif d_left is not None and d_left < L:
            status = "critical"
        elif usable <= rop or stock <= min_level:
            status = "reorder"
        elif d_left is not None and d_left <= L + R:
            status = "low_soon"
        if status in ("out_of_stock", "critical", "reorder"):
            qty = max(1, int(math.ceil(target - usable)))
        if status in ("low_soon", "ok") and has_demand:
            order_in = days_until(daily, max(0.0, usable - rop))
        stockout = (today + dt.timedelta(days=int(d_left))) if d_left is not None and has_demand else None
        conf = "high" if (r["avail_days"] >= 28 and r["sale_days"] >= 10) else "medium" if (r["avail_days"] >= 14 and r["sale_days"] >= 4) else "low"
        overstock = bool(has_demand and d_left is not None and d_left > 60 and usable > 0) or (has_demand and d_left is None and usable > 0)
        item = {
            "id": p["id"], "name": p["name"], "category": p.get("category", ""), "stock": stock,
            "usable_stock": usable, "expiry_risk_units": risk, "manual_reorder_level": min_level,
            "units_sold": r["units"], "avg_daily": round(r["avg"], 2), "recent_daily": round(r["recent7"], 2),
            "forecast_daily": round(base * f["trend"], 2), "trend_pct": round((f["trend"] - 1) * 100, 1),
            "sigma_daily": round(f["sigma"], 2), "forecast_lead_demand": round(fc_L, 1),
            "safety_stock": int(math.ceil(ss)), "reorder_point": int(math.ceil(rop)), "target_stock": int(math.ceil(target)),
            "days_of_cover": None if (d_left is None or not has_demand) else round(d_left, 1),
            "stockout_date": str(stockout) if stockout else None,
            "order_in_days": None if order_in is None else round(order_in, 1),
            "recommended_qty": qty, "status": status, "classification": r["cls"], "confidence": conf,
            "overstock": overstock, "forecast_error_pct": None if f["wape"] is None else round(100 * f["wape"], 1),
            "sold_today": sales.get(p["id"], {}).get(today, 0),
            "history_days_used": r["avail_days"], "sale_days": r["sale_days"], "stockout_days_skipped": r["skipped"],
        }
        item["explanation"] = explain(item, f, L, R, Z, bool(f["weekday_pattern"]))
        out.append(item)

    prio = {"out_of_stock": 0, "critical": 1, "reorder": 2, "low_soon": 3, "ok": 4, "no_sales": 5}
    out.sort(key=lambda x: (prio[x["status"]], x["days_of_cover"] if x["days_of_cover"] is not None else 9999, x["name"]))
    result["products"] = out
    cnt = lambda k, v: sum(1 for x in out if x[k] == v)
    result["summary"] = {
        "products": len(out), "fast": cnt("classification", "fast"), "medium": cnt("classification", "medium"),
        "slow": cnt("classification", "slow"), "no_sales": cnt("classification", "no_sales"),
        "reorder_now": sum(1 for x in out if x["status"] in ("out_of_stock", "critical", "reorder")),
        "low_soon": cnt("status", "low_soon"), "overstocked": sum(1 for x in out if x["overstock"]),
        "total_recommended_units": sum(x["recommended_qty"] for x in out),
    }
    return result


def explain(it, f, L, R, Z, wd):
    e = []
    e.append(f"History: sold {it['units_sold']} units over the last {it['history_days_used']} usable days "
             f"({it['avg_daily']}/day on average, {it['recent_daily']}/day in the last 7 days; sold on {it['sale_days']} of those days)."
             + (f" {it['stockout_days_skipped']} out-of-stock day(s) were ignored." if it["stockout_days_skipped"] else ""))
    if it["status"] == "no_sales":
        e.append("No sales in the history window, so no demand is predicted. Check whether this item should stay in the range before ordering more.")
        if it.get("sold_today"):
            e.append(f"{it['sold_today']} unit(s) were sold today, but today only counts once the day is complete, so a forecast will appear tomorrow.")
        if it["stock"] > 0:
            e.append(f"{it['stock']} units are sitting in stock (slow / dead stock).")
        return e
    tr = it["trend_pct"]
    e.append(f"Forecast: about {it['forecast_daily']} units/day (recent-weighted average"
             + (f", sales are {'rising' if tr > 0 else 'falling'} {abs(tr)}% (damped)" if abs(tr) >= 1 else ", no clear trend")
             + (", weekday pattern applied" if wd else ", not enough history for a weekday pattern yet") + ").")
    s = f"Stock on hand: {it['stock']}"
    if it["expiry_risk_units"]:
        s += f", of which {it['expiry_risk_units']} unit(s) are expired or will expire before they can be sold, leaving {it['usable_stock']} usable"
    if it["days_of_cover"] is not None:
        s += f". At the forecast rate this lasts about {it['days_of_cover']} days (until {it['stockout_date']})."
    else:
        s += "."
    e.append(s)
    e.append(f"Safety stock = {Z} x {it['sigma_daily']} (daily forecast error) x sqrt({L} lead days) = {it['safety_stock']}. "
             f"Reorder point = {it['forecast_lead_demand']} (demand during lead time) + {it['safety_stock']} = {it['reorder_point']}.")
    if it["recommended_qty"]:
        e.append(f"Order-up-to level = demand for {L + R} days + safety stock = {it['target_stock']}. "
                 f"Recommended order = {it['target_stock']} - {it['usable_stock']} usable = {it['recommended_qty']} units.")
    elif it["order_in_days"] is not None:
        e.append(f"No order needed yet. Stock reaches the reorder point in about {it['order_in_days']} days.")
    if it["manual_reorder_level"] and it["stock"] <= it["manual_reorder_level"]:
        e.append(f"Stock is at or below the reorder level you set manually ({it['manual_reorder_level']}).")
    if it["overstock"]:
        e.append("Overstocked: more than 60 days of cover at the current sales rate. Avoid ordering more.")
    q = {"high": "Confidence: high (4+ weeks of data).", "medium": "Confidence: medium (2-4 weeks of data).",
         "low": "Confidence: LOW - less than 2 weeks of data or very few sale days. Treat as a guide only."}[it["confidence"]]
    if it["forecast_error_pct"] is not None:
        q += f" Back-test: the model's day-by-day error over the last 14 days was {it['forecast_error_pct']}%."
    e.append(q)
    return e


def logic_text(L, R, H, Z):
    return [
        f"Data used: every saved bill (units sold per product per day) for the last {H} days, plus the daily stock level kept in the inventory history and each batch's expiry date.",
        "Days when a product was out of stock and sold nothing are ignored, because they show an empty shelf, not lack of demand. Today is left out until it is complete.",
        "Forecast: sales are smoothed with an exponential moving average (recent days count more). If there are 4+ weeks of data, a weekday pattern (busy Saturdays etc.) is applied. If the last 7 days differ from the 7 before, half of that change is added as a trend.",
        "Fast / slow: products are ranked by units sold. The products that together make the first 70% of all units sold are FAST, the next 25% are MEDIUM, and the last 5% are SLOW. Products with no sales are shown as NO SALES.",
        f"Safety stock = {Z} x daily forecast error x sqrt(lead time of {L} days). It protects against busier-than-expected days (about 95% service level).",
        f"Reorder point = forecast demand during the {L}-day lead time + safety stock. When usable stock falls to this level, order now.",
        f"Recommended order quantity = demand for {L + R} days (lead time + {R} cover days) + safety stock - usable stock. Units that are expired or will expire before they can be sold are not counted as usable.",
        "Low-stock prediction: the date when cumulative forecast demand reaches the stock on hand. 'Critical' means stock runs out before a new order could arrive.",
        "Nothing here is random: the same data always gives the same result. With under 2 weeks of history the confidence is shown as LOW.",
    ]


# ------------------------------------------------------------------ database loader
def load_inputs(shop, today, history_days=None):
    from .models import BillItem, InventorySnapshot, Product
    from .util import local

    H = int(history_days if history_days is not None else settings.PRED_HISTORY_DAYS)
    prods = [{"id": p.client_id, "name": p.name, "category": p.category, "stock": p.stock,
              "reorder_level": p.reorder_level, "batches": p.batches} for p in Product.objects.filter(shop=shop)]
    sales = defaultdict(lambda: defaultdict(int))
    rows = BillItem.objects.filter(bill__shop=shop, bill__time__date__gte=today - dt.timedelta(days=H + 2)).values_list("product_id", "bill__time", "qty")
    for pid, t, q in rows:
        sales[pid][local(t).date()] += q
    snaps = defaultdict(dict)
    for cid, d, s in InventorySnapshot.objects.filter(product__shop=shop).values_list("product__client_id", "date", "stock"):
        snaps[cid][d] = s
    return prods, sales, snaps
