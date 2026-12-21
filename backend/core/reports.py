"""
Report data (sales, profit, inventory, customer footfall) + PDF and Excel writers.

Every report is built as one plain structure (see `_report`) so the same data feeds the
on-screen preview (JSON), the Excel file and the PDF file - the three can never disagree.
"""
import datetime as dt
import io
from collections import defaultdict
from decimal import Decimal

from django.conf import settings

from . import footfall as ff
from . import prediction
from .models import Bill, BillItem, FootEntry, InventorySnapshot, Product, StockReceipt, WriteOff
from .util import day_start, local, today_local

KINDS = ("stock", "restock", "bills", "sales", "profit", "inventory", "footfall")
SOURCE_LABEL = {"app": "Webcam / manual counter", "none": "no footfall data"}


def f2(x):
    return round(float(x), 2)


def fmt_date(d):
    return d.strftime("%d %b %Y")


def col(key, label, typ="text", width=12):
    return {"key": key, "label": label, "type": typ, "width": width}


def _report(kind, title, from_date, to_date, summary, sheets, notes=None):
    for sh in sheets:   # keep only the displayed columns (drops internal helper values)
        keys = [c["key"] for c in sh["columns"]]
        sh["rows"] = [{k: r.get(k) for k in keys} for r in sh["rows"]]
    return {
        "kind": kind, "title": title, "store": settings.STORE_NAME,
        "subtitle": f"{fmt_date(from_date)} to {fmt_date(to_date)}", "from": str(from_date), "to": str(to_date),
        "generated": local(dt.datetime.now(dt.timezone.utc)).strftime("%d %b %Y, %H:%M"),
        "summary": [{"label": l, "value": v, "type": t} for l, v, t in summary], "sheets": sheets, "notes": notes or [],
    }


# ---------------------------------------------------------------- footfall helpers
def pick_source(shop, source, from_date, to_date):
    s, e = day_start(from_date), day_start(to_date + dt.timedelta(days=1))
    return "app" if FootEntry.objects.filter(shop=shop, time__gte=s, time__lt=e).exists() else "none"


def first_data_date(shop, source):
    e = FootEntry.objects.filter(shop=shop).order_by("time").first() if source == "app" else None
    return local(e.time).date() if e else None


def entries_by_day(shop, source, from_date, to_date):
    if source == "none":
        return {}, source
    counts, _ = ff.get_counts(shop, source, from_date, to_date)
    out = defaultdict(int)
    for c in counts:
        if c.direction == "in":
            out[local(c.time).date()] += 1
    return out, source


# ---------------------------------------------------------------- sales data
def sale_lines(shop, from_date, to_date, q=""):
    """One dict per sold line with discount allocated, so revenue/profit are net of discount (GST excluded)."""
    start, end = day_start(from_date), day_start(to_date + dt.timedelta(days=1))
    items = BillItem.objects.filter(bill__shop=shop, bill__time__gte=start, bill__time__lt=end).select_related("bill")
    q = (q or "").strip().lower()
    lines = []
    for it in items:
        b = it.bill
        gross = Decimal(it.qty) * it.price
        factor = Decimal(1) - (b.discount / b.subtotal if b.subtotal and b.subtotal > 0 else Decimal(0))
        net = gross * factor
        lines.append({"bill": b, "pid": it.product_id, "name": it.name, "qty": it.qty, "price": it.price,
                      "cost": it.cost, "gross": gross, "net": net, "date": local(b.time).date()})
    return lines


def aggregate_products(lines, products, q=""):
    q = (q or "").strip().lower()
    agg = {}
    for ln in lines:
        a = agg.setdefault(ln["pid"], {"pid": ln["pid"], "name": ln["name"], "qty": 0, "gross": Decimal(0), "net": Decimal(0),
                                       "cost_qty": 0, "cogs": Decimal(0), "net_known": Decimal(0), "bills": set()})
        a["qty"] += ln["qty"]
        a["gross"] += ln["gross"]
        a["net"] += ln["net"]
        a["bills"].add(ln["bill"].bill_no)
        if ln["cost"] is not None:
            a["cost_qty"] += ln["qty"]
            a["cogs"] += ln["cost"] * ln["qty"]
            a["net_known"] += ln["net"]
    rows = []
    for a in agg.values():
        p = products.get(a["pid"])
        cat = p.category if p else ""
        if q and q not in (a["name"] + " " + cat).lower():
            continue
        known = a["cost_qty"] > 0
        profit = (a["net_known"] - a["cogs"]) if known else None
        rows.append({
            "name": a["name"] if not p else p.name, "category": cat, "qty": a["qty"],
            "cost": f2(a["cogs"] / a["cost_qty"]) if known else (f2(p.cost) if p and p.cost else None),
            "price": f2(a["gross"] / a["qty"]) if a["qty"] else 0,
            "revenue": f2(a["net"]), "cogs": f2(a["cogs"]) if known else None,
            "profit": f2(profit) if known else None,
            "margin": f2(100 * profit / a["net_known"]) if known and a["net_known"] else None,
            "partial_cost": known and a["cost_qty"] < a["qty"],
            "stock": p.stock if p else None, "bills": len(a["bills"]),
            "_net_known": a["net_known"], "_profit": profit,
        })
    rows.sort(key=lambda r: (-r["revenue"], r["name"]))
    return rows


def totals_row(rows, keys):
    t = {}
    for k in keys:
        vals = [r[k] for r in rows if r.get(k) is not None]
        t[k] = f2(sum(vals)) if vals else None
    return t


def summary_numbers(lines, bills_qs):
    revenue = sum((ln["net"] for ln in lines), Decimal(0))
    known = [ln for ln in lines if ln["cost"] is not None]
    profit = sum((ln["net"] - ln["cost"] * ln["qty"] for ln in known), Decimal(0))
    rev_known = sum((ln["net"] for ln in known), Decimal(0))
    return {
        "revenue": revenue, "profit": profit, "rev_known": rev_known, "qty": sum(ln["qty"] for ln in lines),
        "missing_cost_lines": len(lines) - len(known), "bills": len({ln["bill"].bill_no for ln in lines}),
        "gst": sum((b.gst for b in bills_qs), Decimal(0)), "discount": sum((b.discount for b in bills_qs), Decimal(0)),
        "collected": sum((b.total for b in bills_qs), Decimal(0)),
    }


def bills_in_range(shop, from_date, to_date):
    return list(Bill.objects.filter(shop=shop, time__gte=day_start(from_date), time__lt=day_start(to_date + dt.timedelta(days=1))).prefetch_related("items"))


def day_rows(shop, lines, bills, from_date, to_date, fsource):
    by = defaultdict(lambda: {"bills": set(), "qty": 0, "revenue": Decimal(0), "profit": Decimal(0), "has_cost": False})
    for ln in lines:
        d = by[ln["date"]]
        d["bills"].add(ln["bill"].bill_no)
        d["qty"] += ln["qty"]
        d["revenue"] += ln["net"]
        if ln["cost"] is not None:
            d["profit"] += ln["net"] - ln["cost"] * ln["qty"]
            d["has_cost"] = True
    entries, used = entries_by_day(shop, fsource, from_date, to_date)
    first = first_data_date(shop, used)
    rows, d = [], from_date
    while d <= to_date:
        x = by.get(d)
        rows.append({"date": str(d), "bills": len(x["bills"]) if x else 0, "qty": x["qty"] if x else 0,
                     "revenue": f2(x["revenue"]) if x else 0.0,
                     "profit": f2(x["profit"]) if x and x["has_cost"] else (0.0 if not x else None),
                     "customers": None if (used == "none" or first is None or d < first) else entries.get(d, 0)})
        d += dt.timedelta(days=1)
    return rows, used


# ---------------------------------------------------------------- the four reports
def build(shop, kind, from_date, to_date, q="", source="auto"):
    if kind not in KINDS:
        raise ValueError("Unknown report. Use sales, profit, inventory or footfall.")
    if to_date < from_date:
        raise ValueError("'to' date is before 'from' date.")
    if (to_date - from_date).days > 3700:
        raise ValueError("Date range is too long.")
    rep = {"stock": build_stock, "restock": build_restock, "bills": build_bills, "sales": build_sales, "profit": build_profit, "inventory": build_inventory, "footfall": build_footfall}[kind](shop, from_date, to_date, q, source)
    rep["store"] = shop.name          # reports carry the name of the shop they belong to
    return rep


def cost_note(sm):
    if sm["missing_cost_lines"]:
        return [f"{sm['missing_cost_lines']} sold line(s) have no purchase price, so they are left out of profit. Enter the purchase price on the Products page to include them."]
    return []


def build_sales(shop, from_date, to_date, q, source):
    products = {p.client_id: p for p in Product.objects.filter(shop=shop)}
    lines = sale_lines(shop, from_date, to_date)
    bills = bills_in_range(shop, from_date, to_date)
    sm = summary_numbers(lines, bills)
    prows = aggregate_products(lines, products, q)
    drows, used = day_rows(shop, lines, bills, from_date, to_date, pick_source(shop, source, from_date, to_date))
    brows = []
    for b in bills:
        its = list(b.items.all())
        known = [i for i in its if i.cost is not None]
        gross = sum((i.qty * i.price for i in its), Decimal(0))
        factor = Decimal(1) - (b.discount / b.subtotal if b.subtotal and b.subtotal > 0 else Decimal(0))
        profit = sum((i.qty * i.price * factor - i.cost * i.qty for i in known), Decimal(0)) if known else None
        brows.append({"bill_no": b.bill_no, "time": local(b.time).strftime("%Y-%m-%d %H:%M"),
                      "items": ", ".join(f"{i.name} x{i.qty}" for i in its), "qty": sum(i.qty for i in its),
                      "subtotal": f2(b.subtotal), "discount": f2(b.discount), "gst": f2(b.gst), "total": f2(b.total),
                      "profit": f2(profit) if profit is not None else None})
    if q:
        ql = q.lower()
        brows = [r for r in brows if ql in r["items"].lower()]
    pc = [col("name", "Product", "text", 30), col("category", "Category", "text", 14), col("qty", "Qty sold", "int", 9),
          col("cost", "Purchase price", "money", 12), col("price", "Selling price (avg)", "money", 13),
          col("revenue", "Revenue", "money", 13), col("profit", "Profit", "money", 12), col("stock", "Stock balance", "int", 10)]
    dc = [col("date", "Date", "text", 12), col("bills", "Bills", "int", 8), col("qty", "Qty sold", "int", 9),
          col("revenue", "Revenue", "money", 13), col("profit", "Profit", "money", 12), col("customers", "Customers (entries)", "int", 14)]
    bc = [col("bill_no", "Bill no", "text", 14), col("time", "Date and time", "text", 17), col("items", "Items", "text", 48),
          col("qty", "Qty", "int", 6), col("subtotal", "Subtotal", "money", 11), col("discount", "Discount", "money", 10),
          col("gst", "GST", "money", 10), col("total", "Total paid", "money", 12), col("profit", "Profit", "money", 11)]
    summary = [("Total revenue (after discount, excl. GST)", f2(sm["revenue"]), "money"), ("Total quantity sold", sm["qty"], "int"),
               ("Number of bills", sm["bills"], "int"), ("Discount given", f2(sm["discount"]), "money"),
               ("GST collected", f2(sm["gst"]), "money"), ("Total collected from customers", f2(sm["collected"]), "money"),
               ("Profit (items with purchase price)", f2(sm["profit"]), "money")]
    notes = cost_note(sm) + [f"Customers column source: {SOURCE_LABEL[used]}. A dash means no footfall was being recorded yet on that day."]
    return _report("sales", "Sales Report", from_date, to_date, summary, [
        {"name": "Product-wise", "columns": pc, "rows": prows, "totals": {"name": "TOTAL", **totals_row(prows, ["qty", "revenue", "profit"])}},
        {"name": "Day-wise", "columns": dc, "rows": drows, "totals": {"date": "TOTAL", **totals_row(drows, ["bills", "qty", "revenue", "profit", "customers"])}},
        {"name": "Bill-wise", "columns": bc, "rows": brows, "totals": {"bill_no": "TOTAL", **totals_row(brows, ["qty", "subtotal", "discount", "gst", "total", "profit"])}},
    ], notes)


def build_profit(shop, from_date, to_date, q, source):
    products = {p.client_id: p for p in Product.objects.filter(shop=shop)}
    lines = sale_lines(shop, from_date, to_date)
    bills = bills_in_range(shop, from_date, to_date)
    sm = summary_numbers(lines, bills)
    prows = aggregate_products(lines, products, q)
    drows, used = day_rows(shop, lines, bills, from_date, to_date, "none")
    cats = defaultdict(lambda: {"qty": 0, "revenue": 0.0, "cogs": 0.0, "profit": 0.0, "known": False, "net_known": 0.0})
    for r in prows:
        c = cats[r["category"] or "(none)"]
        c["qty"] += r["qty"]
        c["revenue"] += r["revenue"]
        if r["profit"] is not None:
            c["known"] = True
            c["cogs"] += r["cogs"]
            c["profit"] += r["profit"]
            c["net_known"] += float(r["_net_known"])
    crows = [{"category": k, "qty": v["qty"], "revenue": f2(v["revenue"]), "cogs": f2(v["cogs"]) if v["known"] else None,
              "profit": f2(v["profit"]) if v["known"] else None,
              "margin": f2(100 * v["profit"] / v["net_known"]) if v["known"] and v["net_known"] else None} for k, v in sorted(cats.items())]
    pc = [col("name", "Product", "text", 30), col("category", "Category", "text", 14), col("qty", "Qty sold", "int", 9),
          col("cost", "Purchase price", "money", 12), col("price", "Selling price (avg)", "money", 13),
          col("revenue", "Revenue", "money", 13), col("cogs", "Cost of goods", "money", 13), col("profit", "Profit", "money", 12),
          col("margin", "Margin %", "pct", 9), col("stock", "Stock balance", "int", 10)]
    cc = [col("category", "Category", "text", 20), col("qty", "Qty sold", "int", 10), col("revenue", "Revenue", "money", 14),
          col("cogs", "Cost of goods", "money", 14), col("profit", "Profit", "money", 14), col("margin", "Margin %", "pct", 10)]
    dc = [col("date", "Date", "text", 12), col("bills", "Bills", "int", 8), col("qty", "Qty sold", "int", 9),
          col("revenue", "Revenue", "money", 13), col("profit", "Profit", "money", 12)]
    margin = f2(100 * sm["profit"] / sm["rev_known"]) if sm["rev_known"] else None
    summary = [("Total revenue", f2(sm["revenue"]), "money"), ("Cost of goods sold (known)", f2(sm["rev_known"] - sm["profit"]), "money"),
               ("Total profit", f2(sm["profit"]), "money"), ("Profit margin", margin, "pct"), ("Quantity sold", sm["qty"], "int"), ("Bills", sm["bills"], "int")]
    notes = cost_note(sm) + ["Profit = revenue after discount (GST excluded) minus purchase price x quantity."]
    ptot = {"name": "TOTAL", **totals_row(prows, ["qty", "revenue", "cogs", "profit"]), "margin": margin}
    return _report("profit", "Profit Report", from_date, to_date, summary, [
        {"name": "Product-wise", "columns": pc, "rows": prows, "totals": ptot},
        {"name": "Category-wise", "columns": cc, "rows": crows, "totals": {"category": "TOTAL", **totals_row(crows, ["qty", "revenue", "cogs", "profit"]), "margin": margin}},
        {"name": "Day-wise", "columns": dc, "rows": drows, "totals": {"date": "TOTAL", **totals_row(drows, ["bills", "qty", "revenue", "profit"])}},
    ], notes)


def build_inventory(shop, from_date, to_date, q, source):
    today = today_local()
    prods = list(Product.objects.filter(shop=shop))
    lines = sale_lines(shop, from_date, to_date)
    sold = defaultdict(int)
    for ln in lines:
        sold[ln["pid"]] += ln["qty"]
    snap_stock, missing_snap = {}, 0
    if to_date < today:
        for pid, d, s in InventorySnapshot.objects.filter(product__shop=shop, date__lte=to_date).order_by("product__client_id", "-date").values_list("product__client_id", "date", "stock"):
            snap_stock.setdefault(pid, s)
    rows, brows = [], []
    ql = (q or "").strip().lower()
    for p in prods:
        if ql and ql not in (p.name + " " + p.category + " " + p.barcode).lower():
            continue
        stock = p.stock
        if to_date < today:
            if p.client_id in snap_stock:
                stock = snap_stock[p.client_id]
            else:
                missing_snap += 1
        exps = sorted(b["exp"] for b in p.batches if b.get("qty", 0) > 0 and b.get("exp"))
        nxt = exps[0] if exps else ""
        expired_qty = sum(b["qty"] for b in p.batches if b.get("qty", 0) > 0 and b.get("exp") and b["exp"] < str(today))
        soon = nxt and nxt >= str(today) and (dt.date.fromisoformat(nxt[:10]) - today).days <= 15
        status = "Out of stock" if stock <= 0 else "Expired stock" if expired_qty else "Low stock" if stock <= p.reorder_level else "Expiring soon" if soon else "OK"
        cost = f2(p.cost) if p.cost else None
        rows.append({"name": p.name, "category": p.category, "barcode": p.barcode, "cost": cost, "price": f2(p.price), "stock": stock,
                     "value_cost": f2(stock * p.cost) if cost is not None else None, "value_retail": f2(stock * p.price),
                     "reorder": p.reorder_level, "expiry": nxt or "-", "sold": sold.get(p.client_id, 0), "status": status})
        for b in sorted(p.batches, key=lambda b: b.get("exp") or "9"):
            if b.get("qty", 0) > 0:
                brows.append({"name": p.name, "qty": b["qty"], "mfg": b.get("mfg") or "-", "exp": b.get("exp") or "-",
                              "state": "Expired" if b.get("exp") and b["exp"] < str(today) else "OK"})
    rows.sort(key=lambda r: (r["status"] == "OK", r["name"]))
    ic = [col("name", "Product", "text", 28), col("category", "Category", "text", 13), col("barcode", "Barcode", "text", 15),
          col("cost", "Purchase price", "money", 11), col("price", "Selling price", "money", 11), col("stock", "Stock balance", "int", 9),
          col("value_cost", "Stock value (cost)", "money", 13), col("value_retail", "Stock value (selling)", "money", 13),
          col("reorder", "Reorder level", "int", 9), col("expiry", "Next expiry", "text", 11), col("sold", "Qty sold in period", "int", 10),
          col("status", "Status", "text", 12)]
    bc = [col("name", "Product", "text", 30), col("qty", "Qty", "int", 8), col("mfg", "Manufactured", "text", 13), col("exp", "Expiry", "text", 13), col("state", "State", "text", 10)]
    tot = totals_row(rows, ["stock", "value_cost", "value_retail", "sold"])
    summary = [("Products", len(rows), "int"), ("Units in stock", tot["stock"] or 0, "int"),
               ("Stock value at purchase price", tot["value_cost"] or 0, "money"), ("Stock value at selling price", tot["value_retail"] or 0, "money"),
               ("Low / out of stock products", sum(1 for r in rows if r["status"] in ("Low stock", "Out of stock")), "int"),
               ("Units sold in period", tot["sold"] or 0, "int")]
    notes = []
    if to_date < today:
        notes.append(f"Stock balance is the level recorded on or before {fmt_date(to_date)}." + (f" {missing_snap} product(s) had no saved history for that date, so their current stock is shown." if missing_snap else ""))
    else:
        notes.append("Stock balance is the current stock. 'Qty sold in period' uses the selected dates.")
    if any(r["cost"] is None for r in rows):
        notes.append("Products without a purchase price are left out of 'Stock value (cost)'.")
    return _report("inventory", "Inventory Report", from_date, to_date, summary, [
        {"name": "Stock", "columns": ic, "rows": rows, "totals": {"name": "TOTAL", **tot}},
        {"name": "Batches", "columns": bc, "rows": brows, "totals": None},
    ], notes)


def build_footfall(shop, from_date, to_date, q, source):
    used = pick_source(shop, source, from_date, to_date)
    if used == "none":
        counts, stats = [], {}
    else:
        counts, stats = ff.get_counts(shop, used, from_date, to_date)
    sm = ff.summarize(counts, stats, from_date, to_date, "day")
    bills = bills_in_range(shop, from_date, to_date)
    bills_by_day = defaultdict(int)
    for b in bills:
        bills_by_day[local(b.time).date()] += 1
    per_day = defaultdict(lambda: defaultdict(int))
    hour_day = defaultdict(lambda: defaultdict(int))
    for c in counts:
        lt = local(c.time)
        if c.direction == "in":
            per_day[lt.date()][ff.period_of(lt.hour)] += 1
            hour_day[lt.date()][lt.hour] += 1
    drows = []
    for s in sm["series"]:
        d = dt.date.fromisoformat(s["label"])
        pp = per_day.get(d, {})
        hd = hour_day.get(d, {})
        peak = max(hd, key=lambda h: hd[h]) if hd else None
        drows.append({"date": s["label"], "weekday": d.strftime("%a"), "entries": s["entries"], "exits": s["exits"],
                      "morning": pp.get("morning", 0), "afternoon": pp.get("afternoon", 0), "evening": pp.get("evening", 0), "night": pp.get("night", 0),
                      "peak": f"{peak:02d}:00" if peak is not None else "-", "bills": bills_by_day.get(d, 0),
                      "conv": f2(100 * bills_by_day.get(d, 0) / s["entries"]) if s["entries"] else None})
    hrows = [{"hour": f"{h:02d}:00 - {h:02d}:59", "entries": sm["hour_profile"][h]} for h in range(24)]
    prows = [{"period": p["label"], "entries": p["entries"], "exits": p["exits"], "share": p["share"]} for p in sm["periods"]]
    dc = [col("date", "Date", "text", 12), col("weekday", "Day", "text", 6), col("entries", "Customers in", "int", 11), col("exits", "Customers out", "int", 12),
          col("morning", "Morning", "int", 9), col("afternoon", "Afternoon", "int", 10), col("evening", "Evening", "int", 9), col("night", "Night", "int", 8),
          col("peak", "Peak hour", "text", 10), col("bills", "Bills", "int", 8), col("conv", "Bills per 100 visitors", "num", 12)]
    hc = [col("hour", "Hour of day", "text", 16), col("entries", "Customers in", "int", 12)]
    pc = [col("period", "Time of day", "text", 34), col("entries", "Customers in", "int", 12), col("exits", "Customers out", "int", 12), col("share", "Share of entries %", "pct", 14)]
    n_days = (to_date - from_date).days + 1
    busiest = max(drows, key=lambda r: r["entries"]) if drows and sm["totals"]["entries"] else None
    summary = [("Total customers in", sm["totals"]["entries"], "int"), ("Total customers out", sm["totals"]["exits"], "int"),
               ("Average customers per day", f2(sm["totals"]["entries"] / n_days), "num"),
               ("Busiest day", f"{busiest['date']} ({busiest['entries']})" if busiest else "-", "text"),
               ("Peak hour", f"{sm['peak_hour']:02d}:00" if sm["peak_hour"] is not None else "-", "text"), ("Data source", SOURCE_LABEL[used], "text")]
    notes = ["Counts are approximate (webcam / manual counter)."]
    first = first_data_date(shop, used)
    if first and first > from_date:
        notes.append(f"Footfall data for this source starts on {fmt_date(first)}. Earlier days show 0 only because nothing was recorded.")
    if used == "none":
        notes.append("No footfall data exists for these dates. Use the webcam counter, then try again.")
    return _report("footfall", "Customer Footfall Report", from_date, to_date, summary, [
        {"name": "Day-wise", "columns": dc, "rows": drows, "totals": {"date": "TOTAL", **totals_row(drows, ["entries", "exits", "morning", "afternoon", "evening", "night", "bills"])}},
        {"name": "Time of day", "columns": pc, "rows": prows, "totals": None},
        {"name": "Hour profile", "columns": hc, "rows": hrows, "totals": {"hour": "TOTAL", "entries": sm["totals"]["entries"]}},
    ], notes)


# ---------------------------------------------------------------- stock, restock, daily bills
def _between(shop, model, from_date, to_date):
    return model.objects.filter(shop=shop, time__gte=day_start(from_date), time__lt=day_start(to_date + dt.timedelta(days=1))).order_by("time")


def stock_flow(shop, from_date, to_date, q=""):
    """Sold, restocked, written off (in the period) and remaining, per product."""
    rows = {p.client_id: {"name": p.name, "category": p.category, "sold": 0, "restocked": 0, "written_off": 0,
                          "remaining": p.stock} for p in Product.objects.filter(shop=shop)}
    if to_date < today_local():   # past period: use the stock saved for that day, if any
        for pid, s in InventorySnapshot.objects.filter(product__shop=shop, date__lte=to_date).order_by("date").values_list("product__client_id", "stock"):
            if pid in rows:
                rows[pid]["remaining"] = s
    moves = [("sold", ln["pid"], ln["qty"]) for ln in sale_lines(shop, from_date, to_date)]
    for key, model in (("restocked", StockReceipt), ("written_off", WriteOff)):
        moves += [(key, x.product_id, x.qty) for x in _between(shop, model, from_date, to_date)]
    for key, pid, qty in moves:
        if pid in rows:
            rows[pid][key] += qty
    ql = (q or "").strip().lower()
    out = sorted((r for r in rows.values() if ql in (r["name"] + " " + r["category"]).lower()), key=lambda r: r["name"])
    totals = {k: sum(r[k] for r in out) for k in ("sold", "restocked", "written_off", "remaining")}
    return {"rows": out, "totals": totals}


def _sheet(name, cols, rows, sum_keys=()):
    return {"name": name, "columns": cols, "rows": rows,
            "totals": {cols[0]["key"]: "TOTAL", **totals_row(rows, sum_keys)} if sum_keys else None}


def build_stock(shop, from_date, to_date, q, source):
    f = stock_flow(shop, from_date, to_date, q)
    t = f["totals"]
    cols = [col("name", "Product", width=30), col("category", "Category", width=14), col("sold", "Sold", "int"),
            col("restocked", "Restocked", "int"), col("written_off", "Written off", "int"), col("remaining", "Remaining", "int")]
    summary = [("Units sold", t["sold"], "int"), ("Units restocked", t["restocked"], "int"), ("Units remaining", t["remaining"], "int")]
    return _report("stock", "Stock Report", from_date, to_date, summary,
                   [_sheet("Stock", cols, f["rows"], ["sold", "restocked", "written_off", "remaining"])])


def build_restock(shop, from_date, to_date, q, source):
    ql = (q or "").strip().lower()
    done = [{"time": local(x.time).strftime("%Y-%m-%d %H:%M"), "name": x.name, "qty": x.qty}
            for x in _between(shop, StockReceipt, from_date, to_date) if ql in x.name.lower()]
    today = today_local()
    prods, sales, snaps = prediction.load_inputs(shop, today)
    pred = {p["id"]: p for p in prediction.run_prediction(prods, sales, snaps, today)["products"]}
    need = []
    for p in prods:
        rec = pred.get(p["id"], {}).get("recommended_qty", 0)
        if ql in p["name"].lower() and (rec or p["stock"] <= p["reorder_level"]):
            need.append({"name": p["name"], "stock": p["stock"], "level": p["reorder_level"],
                         "order": rec or max(p["reorder_level"] * 3 - p["stock"], 1)})
    summary = [("Units restocked", sum(r["qty"] for r in done), "int"), ("Products to restock now", len(need), "int")]
    return _report("restock", "Restock Report", from_date, to_date, summary, [
        _sheet("Restocked", [col("time", "Date and time", width=18), col("name", "Product", width=30), col("qty", "Quantity", "int")], done, ["qty"]),
        _sheet("Need to restock", [col("name", "Product", width=30), col("stock", "In stock", "int"), col("level", "Reorder level", "int"),
                                   col("order", "Suggested order", "int", 15)], need, ["order"]),
    ])


def build_bills(shop, from_date, to_date, q, source):
    ql = (q or "").strip().lower()
    days = defaultdict(list)
    for b in bills_in_range(shop, from_date, to_date):
        if not ql or any(ql in i.name.lower() for i in b.items.all()):
            days[local(b.time).date()].append(b)
    cols = [col("bill_no", "Bill no", width=14), col("time", "Time", width=8), col("name", "Product", width=30),
            col("qty", "Qty", "int", 7), col("price", "Price", "money"), col("amount", "Amount", "money"),
            col("discount", "Discount", "money"), col("gst", "GST", "money"), col("total", "Bill total", "money")]
    sheets, summary_rows = [], []
    for d in sorted(days):
        rows = []
        for b in days[d]:
            for n, i in enumerate(b.items.all()):
                row = {"bill_no": b.bill_no, "time": local(b.time).strftime("%H:%M"), "name": i.name, "qty": i.qty,
                       "price": f2(i.price), "amount": f2(i.qty * i.price)}
                if n == 0:   # bill-level amounts once per bill, so column totals stay correct
                    row.update(discount=f2(b.discount), gst=f2(b.gst), total=f2(b.total))
                rows.append(row)
        sheets.append(_sheet(str(d), cols, rows, ["qty", "amount", "discount", "gst", "total"]))
        summary_rows.append({"date": str(d), "bills": len(days[d]), "qty": sum(r["qty"] for r in rows),
                             "total": f2(sum(b.total for b in days[d]))})
    first = _sheet("Day summary", [col("date", "Date"), col("bills", "Bills", "int"), col("qty", "Items sold", "int"),
                                   col("total", "Total collected", "money", 16)], summary_rows, ["bills", "qty", "total"])
    summary = [("Bills", sum(r["bills"] for r in summary_rows), "int"),
               ("Total collected", f2(sum(r["total"] for r in summary_rows)), "money")]
    return _report("bills", "Daily Bills", from_date, to_date, summary, [first] + sheets)


# ---------------------------------------------------------------- writers
def to_xlsx(rep):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    head = PatternFill("solid", fgColor="0F766E")
    thin = Side(style="thin", color="BBBBBB")
    ws["A1"] = f"{rep['store']} - {rep['title']}"
    ws["A1"].font = Font(size=16, bold=True, color="0F766E")
    ws["A2"] = f"Period: {rep['subtitle']}"
    ws["A3"] = f"Generated: {rep['generated']}"
    r = 5
    for s in rep["summary"]:
        ws.cell(r, 1, s["label"]).font = Font(bold=True)
        c = ws.cell(r, 2, s["value"])
        c.alignment = Alignment(horizontal="right")
        c.number_format = {"money": '"₹"#,##0.00', "pct": '0.0"%"', "int": "#,##0", "num": "#,##0.0"}.get(s["type"], "General")
        r += 1
    r += 1
    for n in rep["notes"]:
        ws.cell(r, 1, "Note: " + n).alignment = Alignment(wrap_text=True, vertical="top")
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=4)
        ws.row_dimensions[r].height = 32
        r += 1
    ws.column_dimensions["A"].width = 46
    ws.column_dimensions["B"].width = 30
    ws.column_dimensions["C"].width = 14
    ws.column_dimensions["D"].width = 14
    fm = {"money": '"₹"#,##0.00', "pct": '0.0"%"', "int": "#,##0", "num": "#,##0.0", "text": "@"}
    for sh in rep["sheets"]:
        w = wb.create_sheet(sh["name"][:31])
        for j, c in enumerate(sh["columns"], 1):
            cell = w.cell(1, j, c["label"])
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = head
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            w.column_dimensions[get_column_letter(j)].width = max(c["width"], len(c["label"]) * 0.9)
        w.row_dimensions[1].height = 32
        for i, row in enumerate(sh["rows"], 2):
            for j, c in enumerate(sh["columns"], 1):
                cell = w.cell(i, j, row.get(c["key"]))
                if c["type"] != "text":
                    cell.number_format = fm[c["type"]]
                    cell.alignment = Alignment(horizontal="right")
        last = len(sh["rows"]) + 1
        if sh.get("totals") and sh["rows"]:
            tr = last + 1
            for j, c in enumerate(sh["columns"], 1):
                cell = w.cell(tr, j, sh["totals"].get(c["key"]))
                cell.font = Font(bold=True)
                cell.border = Border(top=Side(style="medium"))
                if c["type"] != "text":
                    cell.number_format = fm[c["type"]]
        if not sh["rows"]:
            w.cell(2, 1, "No data for these dates.").font = Font(italic=True, color="888888")
        w.freeze_panes = "A2"
        if sh["rows"]:
            w.auto_filter.ref = f"A1:{get_column_letter(len(sh['columns']))}{last}"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def to_pdf(rep):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    teal = colors.HexColor("#0f766e")
    ss = getSampleStyleSheet()
    cellp = ParagraphStyle("c", parent=ss["Normal"], fontSize=7.5, leading=9)
    hp = ParagraphStyle("h", parent=cellp, textColor=colors.white, fontName="Helvetica-Bold", alignment=1)
    boldp = ParagraphStyle("b", parent=cellp, fontName="Helvetica-Bold")
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4), leftMargin=12 * mm, rightMargin=12 * mm, topMargin=14 * mm, bottomMargin=14 * mm,
                            title=f"{rep['store']} - {rep['title']}", author=rep["store"])
    avail = landscape(A4)[0] - 24 * mm

    def num(v, typ):
        if v is None or v == "":
            return "-"
        if typ == "money":
            return f"{v:,.2f}"
        if typ == "int":
            return f"{int(v):,}"
        if typ == "pct":
            return f"{v:.1f}%"
        if typ == "num":
            return f"{v:,.1f}"
        return str(v)

    story = [Paragraph(f"<b>{rep['store']}</b>", ParagraphStyle("t0", parent=ss["Title"], fontSize=11, textColor=colors.grey, alignment=0, spaceAfter=0)),
             Paragraph(rep["title"], ParagraphStyle("t1", parent=ss["Title"], fontSize=20, textColor=teal, alignment=0, spaceAfter=2)),
             Paragraph(f"Period: {rep['subtitle']} &nbsp;&nbsp;|&nbsp;&nbsp; Generated: {rep['generated']}", ss["Normal"]), Spacer(1, 8)]
    cells, rowc = [], []
    for s in rep["summary"]:
        t = "money" if s["type"] == "money" else s["type"]
        v = num(s["value"], t)
        if s["type"] == "money":
            v = "Rs. " + v
        rowc += [Paragraph(f"<font color='#5b6b66'>{s['label']}</font>", cellp), Paragraph(f"<b>{v}</b>", ParagraphStyle("sv", parent=cellp, fontSize=9))]
        if len(rowc) == 4:
            cells.append(rowc)
            rowc = []
    if rowc:
        cells.append(rowc + [""] * (4 - len(rowc)))
    if cells:
        st = Table(cells, colWidths=[avail * .28, avail * .22, avail * .28, avail * .22])
        st.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), .5, colors.lightgrey), ("INNERGRID", (0, 0), (-1, -1), .25, colors.lightgrey),
                                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f4f8f7")), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                                ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
        story += [st, Spacer(1, 6)]
    for n in rep["notes"]:
        story.append(Paragraph(f"<font color='#b86e00'>Note:</font> {n}", cellp))
    for sh in rep["sheets"]:
        story += [Spacer(1, 12), Paragraph(f"<b>{sh['name']}</b>", ParagraphStyle("h2", parent=ss["Heading2"], textColor=teal, fontSize=12, spaceAfter=4))]
        if not sh["rows"]:
            story.append(Paragraph("<i>No data for these dates.</i>", cellp))
            continue
        cols = sh["columns"]
        wsum = sum(c["width"] for c in cols)
        widths = [avail * c["width"] / wsum for c in cols]
        data = [[Paragraph(c["label"] + (" (Rs.)" if c["type"] == "money" else ""), hp) for c in cols]]
        for row in sh["rows"]:
            data.append([Paragraph(str(row.get(c["key"]) if row.get(c["key"]) is not None else "-"), cellp) if c["type"] == "text"
                         else Paragraph(num(row.get(c["key"]), c["type"]), ParagraphStyle("r", parent=cellp, alignment=2)) for c in cols])
        if sh.get("totals"):
            data.append([Paragraph(str(sh["totals"].get(c["key"], "")) if c["type"] == "text" else num(sh["totals"].get(c["key"]), c["type"]),
                                   ParagraphStyle("tr", parent=boldp, alignment=0 if c["type"] == "text" else 2)) for c in cols])
        t = Table(data, colWidths=widths, repeatRows=1)
        style = [("BACKGROUND", (0, 0), (-1, 0), teal), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("GRID", (0, 0), (-1, -1), .25, colors.HexColor("#cfd8d5")),
                 ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f4f8f7")]),
                 ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]
        if sh.get("totals"):
            style += [("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#dff0ec")), ("LINEABOVE", (0, -1), (-1, -1), 1, teal)]
        t.setStyle(TableStyle(style))
        story.append(t)

    def footer(canvas, d):
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(colors.grey)
        canvas.drawString(12 * mm, 8 * mm, f"{rep['store']} - {rep['title']} - {rep['subtitle']}")
        canvas.drawRightString(landscape(A4)[0] - 12 * mm, 8 * mm, f"Page {d.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()
