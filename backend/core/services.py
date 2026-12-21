"""
All shop business logic lives here. Views only check who is calling and pass the data in.

Rules every function follows:
  * It only touches rows of the shop it is given (so users of other shops can never be affected).
  * It runs inside a database transaction and bumps the shop's revision counters (touch) so
    every other browser of the same shop notices the change on its next poll.
"""
import datetime as dt
import re
import uuid
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from rest_framework.exceptions import APIException

from .models import (ROLE_ADMIN, ROLE_MANAGER, ROLE_RANK, ROLE_STAFF, ActivityLog, AlertDismissal, AuditCount, Bill,
                     BillItem, FestivalEvent, FootEntry, InventorySnapshot, Membership, Product, ReturnRecord, Shop,
                     StockReceipt, WriteOff, default_cfg, new_shop_code)
from .util import day_start, local, now, parse_any_datetime, to_decimal, to_int, today_local

User = get_user_model()
SECTIONS = ("products", "bills", "foot", "misc", "team")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CENT = Decimal("0.01")
MAX_MONEY = Decimal("9999999999.99")


class ApiError(APIException):
    """A problem the user can fix. Becomes  {"detail": "..."}  with the given HTTP status."""
    status_code = 400

    def __init__(self, detail, status=400):
        super().__init__(detail)
        self.status_code = status


# ------------------------------------------------------------------ small helpers
def q2(d):
    return Decimal(d).quantize(CENT, rounding=ROUND_HALF_UP)


def fl(d):
    return None if d is None else float(d)


def iso_z(d):
    """JavaScript-style UTC timestamp, e.g. 2026-12-21T03:15:00.000Z (what the front-end already expects)."""
    d = d.astimezone(dt.timezone.utc)
    return d.strftime("%Y-%m-%dT%H:%M:%S.") + f"{d.microsecond // 1000:03d}Z"


def norm_code(s):
    """Barcode comparison key: ignores case and leading zeros (the camera often drops or adds them)."""
    s = str(s or "").strip()
    return s.lstrip("0").lower() or ("0" if s else "")


def clean_text(v, n):
    return str(v if v is not None else "").strip()[:n]


def clean_date(v):
    v = clean_text(v, 20)
    if v and not DATE_RE.match(v):
        raise ApiError("Dates must look like 2026-12-31.")
    return v


def touch(shop, *sections):
    """Tell every browser of this shop that something changed."""
    Shop.objects.filter(pk=shop.pk).update(**{f"rev_{s}": F(f"rev_{s}") + 1 for s in sections})


def log(shop, user, action, detail=""):
    ActivityLog.objects.create(shop=shop, user=user, email=getattr(user, "email", "") or "", action=action, detail=str(detail)[:300])
    touch(shop, "team")


def lock_shop(shop):
    return Shop.objects.select_for_update().get(pk=shop.pk)


# ------------------------------------------------------------------ accounts
def clean_email(raw):
    e = str(raw or "").strip().lower()
    try:
        validate_email(e)
    except ValidationError:
        raise ApiError("Enter a valid email address.")
    if len(e) > 150:
        raise ApiError("That email address is too long.")
    return e


def check_password(password, email):
    try:
        validate_password(password or "", user=User(username=email, email=email))
    except ValidationError as e:
        raise ApiError(" ".join(e.messages))


def email_taken(email):
    return User.objects.filter(username__iexact=email).exists() or User.objects.filter(email__iexact=email).exists()


def create_user(email, password):
    if email_taken(email):
        raise ApiError("An account with this email already exists. Log in instead.", 409)
    check_password(password, email)
    return User.objects.create_user(username=email, email=email, password=password)


def create_shop_for(user, name):
    """The user becomes Admin of a new shop. The first admin also adopts the data of an old single-store database, if any."""
    name = clean_text(name, 120) or "My Store"
    owned = Membership.objects.values("shop_id")
    shop = Shop.objects.select_for_update().filter(unclaimed=True).exclude(pk__in=owned).first()
    if shop:
        shop.unclaimed, shop.name = False, name
        shop.save(update_fields=["unclaimed", "name"])
    else:
        shop = Shop.objects.create(name=name)
    Membership.objects.create(user=user, shop=shop, role=ROLE_ADMIN)
    log(shop, user, "shop", f"Shop created: {name}")
    return shop


def join_shop_by_code(user, code):
    code = re.sub(r"[^A-Za-z0-9]", "", str(code or "")).upper()
    shop = Shop.objects.filter(code=code).first() if code else None
    if not shop:
        raise ApiError("No shop has that code. Check the code with your shop admin.", 404)
    Membership.objects.create(user=user, shop=shop, role=ROLE_STAFF)
    log(shop, user, "join", f"{user.email} joined the shop")
    return shop


def find_shop_by_code(code):
    code = re.sub(r"[^A-Za-z0-9]", "", str(code or "")).upper()
    return Shop.objects.filter(code=code).first() if code else None


# ------------------------------------------------------------------ products
def pub_product(p):
    return {"id": p.client_id, "name": p.name, "barcode": p.barcode, "cat": p.category, "price": float(p.price),
            "cost": fl(p.cost), "min": p.reorder_level, "batches": p.batches}


def set_batches(p, batches):
    clean = []
    for b in batches:
        if isinstance(b, dict):
            clean.append({"qty": to_int(b.get("qty")), "mfg": clean_text(b.get("mfg"), 20), "exp": clean_text(b.get("exp"), 20)})
    p.batches = clean
    p.stock = sum(b["qty"] for b in clean)


def snapshot(p):
    InventorySnapshot.objects.update_or_create(product=p, date=today_local(), defaults={"stock": p.stock})


def save_product_stock(p):
    p.stock = sum(to_int(b.get("qty")) for b in p.batches)
    p.save()
    snapshot(p)


def fifo_take(batches, qty, only_expired=False):
    """Take up to `qty` units, earliest expiry first. Returns how many units were taken."""
    n, today = qty, str(today_local())
    batches.sort(key=lambda b: b.get("exp") or "9")
    for b in batches:
        if only_expired and not (b.get("exp") and b["exp"] < today):
            continue
        x = max(0, min(to_int(b.get("qty")), n))
        b["qty"] = to_int(b.get("qty")) - x
        n -= x
    return qty - n


def _product_fields(d):
    name, barcode = clean_text(d.get("name"), 200), clean_text(d.get("barcode"), 64)
    if not name or not barcode:
        raise ApiError("Enter a name and barcode.")
    price = to_decimal(d.get("price"))
    cost = to_decimal(d.get("cost"), None) if d.get("cost") not in (None, "", 0, "0") else None
    if price < 0 or price > MAX_MONEY or (cost is not None and (cost < 0 or cost > MAX_MONEY)):
        raise ApiError("Prices must be between 0 and 9,999,999,999.")
    mn = to_int(d.get("min"))
    if mn < 0 or mn > 10**7:
        raise ApiError("Reorder level must be 0 or more.")
    return {"name": name, "barcode": barcode, "category": clean_text(d.get("cat"), 100), "price": q2(price),
            "cost": q2(cost) if cost else None, "reorder_level": mn}


def _barcode_taken(shop, barcode, except_cid=None):
    key = norm_code(barcode)
    return any(norm_code(b) == key for cid, b in Product.objects.filter(shop=shop).values_list("client_id", "barcode") if cid != except_cid)


@transaction.atomic
def create_product(shop, user, d):
    lock_shop(shop)
    f = _product_fields(d)
    if _barcode_taken(shop, f["barcode"]):
        raise ApiError("That barcode already exists.", 409)
    p = Product.objects.create(shop=shop, client_id=uuid.uuid4().hex[:12], batches=[], stock=0, **f)
    snapshot(p)
    touch(shop, "products")
    log(shop, user, "product", f"Added product {p.name} ({p.barcode})")
    return p


@transaction.atomic
def update_product(shop, user, cid, d):
    lock_shop(shop)
    p = Product.objects.select_for_update().filter(shop=shop, client_id=cid).first()
    if not p:
        raise ApiError("That product no longer exists.", 404)
    f = _product_fields(d)
    if _barcode_taken(shop, f["barcode"], cid):
        raise ApiError("That barcode already exists.", 409)
    old = (p.name, p.price)
    for k, v in f.items():
        setattr(p, k, v)
    p.save()
    touch(shop, "products")
    note = f"Edited product {p.name}" + (f" (price {old[1]} to {p.price})" if old[1] != p.price else "")
    log(shop, user, "product", note)
    return p


@transaction.atomic
def delete_product(shop, user, cid):
    p = Product.objects.select_for_update().filter(shop=shop, client_id=cid).first()
    if not p:
        raise ApiError("That product no longer exists.", 404)
    name = p.name
    p.delete()
    AuditCount.objects.filter(shop=shop, product_id=cid).delete()
    touch(shop, "products", "misc")
    log(shop, user, "product", f"Deleted product {name}")


def find_product(shop, codes):
    """Match a scanned/typed value against product barcodes or ids. `codes` may hold several candidates (QR JSON/URL fields)."""
    codes = [str(c).strip() for c in codes if str(c or "").strip()]
    if not codes:
        return None
    wanted = {norm_code(c) for c in codes}
    for p in Product.objects.filter(shop=shop):
        if norm_code(p.barcode) in wanted or p.client_id in codes:
            return p
    return None


# ------------------------------------------------------------------ stock
@transaction.atomic
def receive_stock(shop, user, cid, qty, mfg, exp):
    qty = to_int(qty)
    if qty < 1 or qty > 10**6:
        raise ApiError("Enter a quantity between 1 and 1,000,000.")
    mfg, exp = clean_date(mfg), clean_date(exp)
    p = Product.objects.select_for_update().filter(shop=shop, client_id=cid).first()
    if not p:
        raise ApiError("That product no longer exists.", 404)
    p.batches = list(p.batches) + [{"qty": qty, "mfg": mfg, "exp": exp}]
    save_product_stock(p)
    StockReceipt.objects.create(shop=shop, product_id=cid, name=p.name, qty=qty, time=now(), mfg=mfg, exp=exp, by=user.email)
    touch(shop, "products")
    log(shop, user, "stock", f"Received {qty} of {p.name}")
    return p


@transaction.atomic
def write_off(shop, user, cid, qty, reason):
    reason = reason if reason in ("Expired", "Damaged", "Other") else "Other"
    p = Product.objects.select_for_update().filter(shop=shop, client_id=cid).first()
    if not p:
        raise ApiError("That product no longer exists.", 404)
    qty = to_int(qty)
    if qty < 1:
        raise ApiError("Enter a quantity.")
    taken = fifo_take(p.batches, min(qty, p.stock), only_expired=(reason == "Expired"))
    if not taken:
        raise ApiError("No matching stock to write off.", 409)
    save_product_stock(p)
    WriteOff.objects.create(shop=shop, product_id=cid, name=p.name, qty=taken, time=now(), reason=reason, by=user.email)
    touch(shop, "products")
    log(shop, user, "stock", f"Wrote off {taken} of {p.name} ({reason})")
    return taken, p.name


@transaction.atomic
def write_off_expired(shop, user):
    today, total = str(today_local()), 0
    for p in Product.objects.select_for_update().filter(shop=shop):
        n = sum(to_int(b["qty"]) for b in p.batches if b.get("exp") and b["exp"] < today)
        if n > 0:
            fifo_take(p.batches, n, only_expired=True)
            save_product_stock(p)
            WriteOff.objects.create(shop=shop, product_id=p.client_id, name=p.name, qty=n, time=now(), reason="Expired", by=user.email)
            total += n
    if total:
        touch(shop, "products")
        log(shop, user, "stock", f"Wrote off {total} expired units")
    return total


# ------------------------------------------------------------------ billing
@transaction.atomic
def checkout(shop, user, d):
    """Point-of-sale bill. Stock is checked and reduced inside one transaction, so two counters can never sell the same last unit."""
    ref = clean_text(d.get("client_ref"), 64)
    s = lock_shop(shop)
    if ref:
        done = Bill.objects.filter(shop=shop, client_ref=ref).first()
        if done:
            return done                                   # the browser retried after a network hiccup: same bill, no second sale
    want = {}
    for it in d.get("items") or []:
        if not isinstance(it, dict):
            continue
        q = to_int(it.get("q"))
        if q < 1 or q > 100000:
            raise ApiError("Every quantity must be 1 or more.")
        cid = clean_text(it.get("id"), 40)
        want[cid] = want.get(cid, 0) + q
    if not want:
        raise ApiError("The bill is empty. Scan a product first.")
    prods = {p.client_id: p for p in Product.objects.select_for_update().filter(shop=shop, client_id__in=list(want))}
    for cid, q in want.items():
        p = prods.get(cid)
        if not p:
            raise ApiError("A product on this bill was deleted by another user. Remove it and try again.", 409)
        have = sum(max(0, to_int(b.get("qty"))) for b in p.batches)
        if q > have:
            raise ApiError(f"Only {have} of {p.name} in stock. Another counter may have just sold it.", 409)
    disc = min(Decimal(100), max(Decimal(0), to_decimal(d.get("disc"))))
    sub = sum((prods[c].price * q for c, q in want.items()), Decimal(0))
    dv = sub * disc / 100
    gv = (sub - dv) * Decimal(str(s.cfg.get("gst", 0))) / 100
    disc_amt, gst_amt, total = q2(dv), q2(gv), q2(sub - dv + gv)
    method = d.get("payment_method") if d.get("payment_method") in ("Cash", "UPI", "Card") else "Cash"
    received = total
    if method == "Cash" and d.get("received") not in (None, "", 0, "0"):
        received = q2(to_decimal(d.get("received")))
        if received < total:
            raise ApiError(f"Amount received is less than the total (₹{total}).")
    s.bill_seq += 1
    no = f"INV{s.bill_seq:07d}"
    while Bill.objects.filter(shop=shop, bill_no=no).exists():
        s.bill_seq += 1
        no = f"INV{s.bill_seq:07d}"
    s.save(update_fields=["bill_seq"])
    bill = Bill.objects.create(shop=shop, bill_no=no, time=now(), source="Billing counter", subtotal=q2(sub), discount=disc_amt,
                               gst=gst_amt, total=total, customer=clean_text(d.get("customer"), 120), phone=clean_text(d.get("phone"), 30),
                               pay_method=method, received=received, created_by=user.email, client_ref=ref)
    rows = []
    for cid, q in want.items():
        p = prods[cid]
        fifo_take(p.batches, q)
        save_product_stock(p)
        rows.append(BillItem(bill=bill, product_id=cid, name=p.name, qty=q, price=p.price, cost=p.cost if p.cost and p.cost > 0 else None))
    BillItem.objects.bulk_create(rows)
    touch(shop, "products", "bills")
    log(shop, user, "bill", f"Bill {no}: ₹{total} by {method}")
    return bill


@transaction.atomic
def import_bills(shop, user, bills, src, no_stock=False):
    """Bills from a CSV file, the 'Counter feed' test button, the demo data or an old browser backup.
    Lines are matched on barcode. Unknown barcodes are skipped; stock never goes below zero (same as before)."""
    prods = {p.barcode: p for p in Product.objects.select_for_update().filter(shop=shop)}
    dirty, res = {}, {"ok": 0, "dup": 0, "none": 0}
    for b in bills:
        no = re.sub(r"[^\w-]", "", str(b.get("no") or ""))
        when = parse_any_datetime(b.get("t")) or now()
        if not no or Bill.objects.filter(shop=shop, bill_no=no).exists():
            res["dup"] += 1
            continue
        items, miss, total = [], 0, Decimal(0)
        for l in b.get("lines") or []:
            p = prods.get(str(l.get("bc") or "").strip())
            q = to_int(l.get("q"))
            if not p or q == 0:
                miss += 1
                continue
            price = to_decimal(l.get("price")) or p.price
            if not no_stock:
                if q > 0:
                    fifo_take(p.batches, q)
                else:
                    p.batches = list(p.batches) + [{"qty": -q, "mfg": "", "exp": ""}]
                dirty[p.client_id] = p
            items.append(BillItem(product_id=p.client_id, name=p.name, qty=q, price=price, cost=p.cost if p.cost and p.cost > 0 else None))
            total += q * price
        if not items:
            res["none"] += 1
            continue
        bill = Bill.objects.create(shop=shop, bill_no=no, time=when, source=clean_text(src, 60), subtotal=q2(total), total=q2(total),
                                   created_by=user.email, missed=miss)
        for it in items:
            it.bill = bill
        BillItem.objects.bulk_create(items)
        res["ok"] += 1
    for p in dirty.values():
        save_product_stock(p)
    if res["ok"]:
        touch(shop, "bills", "products")
        log(shop, user, "bill", f"{res['ok']} bill(s) imported ({src})")
    return res


@transaction.atomic
def return_bill(shop, user, no):
    """Cancel a bill: its items go back into stock and the bill is removed from sales (as before)."""
    bill = Bill.objects.select_for_update().filter(shop=shop, bill_no=no).prefetch_related("items").first()
    if not bill:
        raise ApiError("That bill was already returned or does not exist.", 404)
    items = list(bill.items.all())
    for it in items:
        p = Product.objects.select_for_update().filter(shop=shop, client_id=it.product_id).first()
        if p:
            p.batches = list(p.batches) + [{"qty": it.qty, "mfg": "", "exp": ""}]
            save_product_stock(p)
    ReturnRecord.objects.create(shop=shop, bill_no=bill.bill_no, time=now(), total=bill.total, by=user.email,
                                items=[{"id": i.product_id, "name": i.name, "q": i.qty, "price": float(i.price)} for i in items])
    bill.delete()
    touch(shop, "bills", "products")
    log(shop, user, "bill", f"Bill {no} returned")


# ------------------------------------------------------------------ footfall, settings, alerts, audit, events
@transaction.atomic
def add_foot(shop, entries):
    rows = []
    for e in entries[:500]:
        when, direction = parse_any_datetime(e.get("t")), e.get("d")
        if when is None or direction not in ("in", "out"):
            continue
        g = e.get("g") if e.get("g") in ("male", "female", "unknown") else "unknown"
        rows.append(FootEntry(shop=shop, time=when, direction=direction, gender=g))
    FootEntry.objects.bulk_create(rows)
    if rows:
        touch(shop, "foot")
    return len(rows)


@transaction.atomic
def save_settings(shop, user, d):
    s = lock_shop(shop)
    if isinstance(d.get("cfg"), dict):
        c, old = d["cfg"], {**default_cfg(), **s.cfg}
        s.cfg = {"exp": min(3650, max(0, to_int(c.get("exp"), old["exp"]))), "nosale": min(3650, max(0, to_int(c.get("nosale"), old["nosale"]))),
                 "queue": min(100000, max(0, to_int(c.get("queue"), old["queue"]))), "gst": min(100, max(0, float(to_decimal(c.get("gst"), Decimal(old["gst"])))))}
        if s.cfg["gst"] == int(s.cfg["gst"]):
            s.cfg["gst"] = int(s.cfg["gst"])
    if "queue" in d:
        s.queue = min(100000, max(0, to_int(d.get("queue"))))
    s.save(update_fields=["cfg", "queue"])
    touch(shop, "misc")
    log(shop, user, "settings", "Alert rules or queue updated")


@transaction.atomic
def dismiss_alert(shop, key):
    key = clean_text(key, 200)
    if key:
        AlertDismissal.objects.get_or_create(shop=shop, key=key)
        touch(shop, "misc")


@transaction.atomic
def set_audit(shop, cid, count):
    if count in (None, ""):
        AuditCount.objects.filter(shop=shop, product_id=cid).delete()
    else:
        AuditCount.objects.update_or_create(shop=shop, product_id=clean_text(cid, 40), defaults={"counted": max(0, to_int(count))})
    touch(shop, "misc")


@transaction.atomic
def add_event(shop, name, start, end):
    name = clean_text(name, 120)
    try:
        s, e = dt.date.fromisoformat(str(start)), dt.date.fromisoformat(str(end))
    except ValueError:
        raise ApiError("Enter a name and both dates.")
    if not name:
        raise ApiError("Enter a name and both dates.")
    if e < s:
        raise ApiError("The end date is before the start date.")
    FestivalEvent.objects.create(shop=shop, name=name, start=s, end=e)
    touch(shop, "misc")


# ------------------------------------------------------------------ team
def _member(shop, mid):
    m = Membership.objects.select_related("user").filter(shop=shop, pk=mid).first()
    if not m:
        raise ApiError("That member is no longer in this shop.", 404)
    return m


def _admins(shop):
    return Membership.objects.filter(shop=shop, role=ROLE_ADMIN).count()


@transaction.atomic
def add_member(shop, actor, actor_role, email, password, role):
    role = role if role in ROLE_RANK else ROLE_STAFF
    if ROLE_RANK[role] >= ROLE_RANK[actor_role] and actor_role != ROLE_ADMIN:
        raise ApiError("Managers can only add Staff. Ask an Admin to add managers.", 403)
    email = clean_email(email)
    user = create_user(email, password)
    Membership.objects.create(user=user, shop=shop, role=role)
    touch(shop, "team")
    log(shop, actor, "team", f"Added {email} as {role}")


@transaction.atomic
def set_member_role(shop, actor, mid, role):
    if role not in ROLE_RANK:
        raise ApiError("Unknown role.")
    lock_shop(shop)
    m = _member(shop, mid)
    if m.role == ROLE_ADMIN and role != ROLE_ADMIN and _admins(shop) <= 1:
        raise ApiError("A shop needs at least one Admin. Make someone else Admin first.", 409)
    m.role = role
    m.save(update_fields=["role"])
    touch(shop, "team")
    log(shop, actor, "team", f"{m.user.email} is now {role}")


@transaction.atomic
def remove_member(shop, actor, actor_role, mid):
    lock_shop(shop)
    m = _member(shop, mid)
    if actor_role != ROLE_ADMIN and m.role != ROLE_STAFF:
        raise ApiError("Managers can only remove Staff.", 403)
    if m.role == ROLE_ADMIN and _admins(shop) <= 1:
        raise ApiError("A shop needs at least one Admin. Make someone else Admin first.", 409)
    email = m.user.email
    m.delete()
    touch(shop, "team")
    log(shop, actor, "team", f"Removed {email}")


@transaction.atomic
def regenerate_code(shop, user):
    lock_shop(shop)
    Shop.objects.filter(pk=shop.pk).update(code=new_shop_code())
    touch(shop, "team")
    log(shop, user, "team", "Shop code changed")


# ------------------------------------------------------------------ whole-shop data operations (Admin only)
def _wipe(shop):
    for m in (Product, Bill, FootEntry, StockReceipt, WriteOff, ReturnRecord, AlertDismissal, AuditCount, FestivalEvent):
        m.objects.filter(shop=shop).delete()
    Shop.objects.filter(pk=shop.pk).update(cfg=default_cfg(), queue=0)


@transaction.atomic
def clear_data(shop, user):
    lock_shop(shop)
    _wipe(shop)
    touch(shop, "products", "bills", "foot", "misc")
    log(shop, user, "data", "All products, bills and footfall cleared")


def _lt(d, hour=0, minute=0):
    return timezone.make_aware(dt.datetime.combine(d, dt.time(hour, minute)))


@transaction.atomic
def load_demo(shop, user):
    """Same sample data the original 'Load demo data' button created."""
    lock_shop(shop)
    _wipe(shop)
    today, t_now = today_local(), now()
    rows = [("Vanilla Ice Cream 500ml", "890100100001", "Frozen", 180, 3, 2, 25), ("Chocolate Ice Cream 500ml", "890100100002", "Frozen", 200, 3, 14, 5),
            ("Full Cream Milk 1L", "890100100003", "Dairy", 66, 10, 40, 4), ("Basmati Rice 5kg", "890100100004", "Grocery", 520, 5, 25, 300),
            ("Biscuit Pack", "890100100005", "Snacks", 30, 20, 15, 90), ("Cola 2L", "890100100006", "Beverages", 95, 8, 60, 150)]
    costs, prods = [120, 140, 50, 380, 21, 70], []
    for i, (name, bc, cat, price, mn, qty, expd) in enumerate(rows):
        p = Product.objects.create(shop=shop, client_id=uuid.uuid4().hex[:12], name=name, barcode=bc, category=cat, price=price, cost=costs[i],
                                   reorder_level=mn, stock=qty,
                                   batches=[{"qty": qty, "mfg": str(today - dt.timedelta(days=60)), "exp": str(today + dt.timedelta(days=expd))}])
        snapshot(p)
        prods.append(p)
    bills, n = [], 1
    for d in range(6, -1, -1):
        for k in range(4 + d % 3):
            p = prods[[0, 2, 3, 4, 5][(d + k) % 5]]
            bills.append({"no": f"D{n}", "t": iso_z(t_now - dt.timedelta(days=d, hours=k)), "lines": [{"bc": p.barcode, "q": 1 + k % 3}]})
            n += 1
    import_bills(shop, user, bills, "Counter feed", no_stock=True)
    foot = []
    for d in range(6, -1, -1):
        day = today - dt.timedelta(days=d)
        for h in range(9, 22):
            w = 5 if 18 <= h <= 20 else 3 if 11 <= h <= 13 else 1
            for i in range(w + (d + h) % 3):
                g = "female" if (h + i + d) % 5 < 2 else "male"
                t = _lt(day, h, i * 7)
                foot.append(FootEntry(shop=shop, time=t, direction="in", gender=g))
                if i % 2 == 0:
                    foot.append(FootEntry(shop=shop, time=t + dt.timedelta(minutes=30), direction="out", gender=g))
    FootEntry.objects.bulk_create(foot, batch_size=2000)
    sold = {}
    for it in BillItem.objects.filter(bill__shop=shop):
        sold[it.product_id] = sold.get(it.product_id, 0) + it.qty
    StockReceipt.objects.bulk_create([StockReceipt(shop=shop, product_id=p.client_id, name=p.name, qty=p.stock + sold.get(p.client_id, 0),
                                                   time=t_now - dt.timedelta(days=6), by=user.email) for p in prods])
    FestivalEvent.objects.create(shop=shop, name="Christmas offer", start=today - dt.timedelta(days=2), end=today)
    Shop.objects.filter(pk=shop.pk).update(queue=3)
    touch(shop, "products", "bills", "foot", "misc")
    log(shop, user, "data", "Demo data loaded")


@transaction.atomic
def import_legacy(shop, user, old):
    """Bring in the data an older (browser-only) SmartMart saved in this browser. Allowed only into an empty shop."""
    lock_shop(shop)
    if Product.objects.filter(shop=shop).exists() or Bill.objects.filter(shop=shop).exists() or FootEntry.objects.filter(shop=shop).exists():
        raise ApiError("This shop already has data. Import is only possible into an empty shop.", 409)
    if not isinstance(old, dict):
        raise ApiError("Nothing to import.")
    seen = set()
    for p in (old.get("products") or [])[:50000]:
        cid = re.sub(r"[^\w-]", "", clean_text(p.get("id"), 40))
        if not cid or cid in seen:
            continue
        seen.add(cid)
        cost = to_decimal(p.get("cost"), None) if p.get("cost") not in (None, "", 0, "0") else None
        prod = Product(shop=shop, client_id=cid, name=clean_text(p.get("name"), 200), barcode=clean_text(p.get("barcode"), 64), category=clean_text(p.get("cat"), 100),
                       price=q2(to_decimal(p.get("price"))), cost=q2(cost) if cost else None, reorder_level=max(0, to_int(p.get("min"))))
        set_batches(prod, p.get("batches") or [])
        prod.save()
        snapshot(prod)
    for b in (old.get("bills") or [])[:200000]:
        no, when = re.sub(r"[^\w-]", "", str(b.get("no") or "")), parse_any_datetime(b.get("t"))
        if not no or not when or Bill.objects.filter(shop=shop, bill_no=no).exists():
            continue
        total = q2(to_decimal(b.get("total")))
        pm = b.get("pm") if b.get("pm") in ("Cash", "UPI", "Card") else ""
        bill = Bill.objects.create(shop=shop, bill_no=no, time=when, source=clean_text(b.get("src"), 60), subtotal=q2(to_decimal(b.get("sub"), total)),
                                   discount=q2(to_decimal(b.get("disc"))), gst=q2(to_decimal(b.get("gst"))), total=total, customer=clean_text(b.get("cust"), 120),
                                   phone=clean_text(b.get("ph"), 30), pay_method=pm, received=q2(to_decimal(b.get("rcv"))) if pm else None,
                                   created_by=clean_text(b.get("by"), 254), missed=max(0, to_int(b.get("miss"))))
        rows = []
        for it in b.get("items") or []:
            cost = to_decimal(it.get("cost"), None) if it.get("cost") not in (None, "") else None
            rows.append(BillItem(bill=bill, product_id=re.sub(r"[^\w-]", "", clean_text(it.get("id"), 40)), name=clean_text(it.get("name"), 200), qty=to_int(it.get("q")),
                                 price=q2(to_decimal(it.get("price"))), cost=q2(cost) if cost and cost > 0 else None))
        BillItem.objects.bulk_create(rows)
    foot = []
    for e in (old.get("foot") or [])[:300000]:
        when = parse_any_datetime(e.get("t"))
        if when and e.get("d") in ("in", "out"):
            foot.append(FootEntry(shop=shop, time=when, direction=e["d"], gender=clean_text(e.get("g"), 10)))
    FootEntry.objects.bulk_create(foot, batch_size=2000)
    by_name = {p.name: p.client_id for p in Product.objects.filter(shop=shop)}
    for key, model in (("rc", StockReceipt), ("wo", WriteOff)):
        for r in (old.get(key) or [])[:100000]:
            when = parse_any_datetime(r.get("t"))
            if not when:
                continue
            kw = {"mfg": clean_text(r.get("mfg"), 20), "exp": clean_text(r.get("exp"), 20)} if model is StockReceipt else {"reason": clean_text(r.get("r"), 20)}
            model.objects.create(shop=shop, product_id=clean_text(r.get("pid") or by_name.get(r.get("name")), 40), name=clean_text(r.get("name"), 200),
                                 qty=to_int(r.get("q")), time=when, by=clean_text(r.get("by"), 254) if model is WriteOff else "", **kw)
    for r in (old.get("rets") or [])[:100000]:
        when = parse_any_datetime(r.get("t"))
        if when:
            ReturnRecord.objects.create(shop=shop, bill_no=clean_text(r.get("no"), 64), time=when, total=q2(to_decimal(r.get("total"))), by=clean_text(r.get("by"), 254))
    for e in (old.get("events") or [])[:1000]:
        try:
            FestivalEvent.objects.create(shop=shop, name=clean_text(e.get("n"), 120) or "Event", start=dt.date.fromisoformat(str(e.get("s"))), end=dt.date.fromisoformat(str(e.get("e"))))
        except ValueError:
            pass
    for k in (old.get("dis") or [])[:10000]:
        AlertDismissal.objects.get_or_create(shop=shop, key=clean_text(k, 200))
    for pid, n in (old.get("audit") or {}).items():
        if pid in seen and n not in ("", None):
            AuditCount.objects.update_or_create(shop=shop, product_id=pid, defaults={"counted": max(0, to_int(n))})
    c = old.get("cfg") if isinstance(old.get("cfg"), dict) else {}
    cfg = default_cfg()
    for k, hi in (("exp", 3650), ("nosale", 3650), ("queue", 100000), ("gst", 100)):
        if c.get(k) is not None:
            cfg[k] = min(hi, max(0, to_int(c[k], cfg[k])))
    Shop.objects.filter(pk=shop.pk).update(cfg=cfg, queue=max(0, to_int(old.get("queue"))))
    touch(shop, "products", "bills", "foot", "misc")
    log(shop, user, "data", "Imported data from the old browser-only version")


# ------------------------------------------------------------------ state sent to the browsers
def build_state(shop, role, known=None):
    """Only the sections whose revision differs from what the browser already has (everything when `known` is None)."""
    revs = dict(Shop.objects.filter(pk=shop.pk).values("rev_products", "rev_bills", "rev_foot", "rev_misc", "rev_team").get())
    revs = {k[4:]: v for k, v in revs.items()}            # read the counters BEFORE the data: a browser may refetch once too often, never too rarely
    s = Shop.objects.get(pk=shop.pk)
    want = lambda sec: known is None or known.get(sec) != revs[sec]
    data, changed = {}, []
    if want("products"):
        changed.append("products")
        data["products"] = [pub_product(p) for p in Product.objects.filter(shop=shop)]
        wo = list(WriteOff.objects.filter(shop=shop).order_by("-time", "-id")[:50])[::-1]
        data["wo"] = [{"t": iso_z(w.time), "pid": w.product_id, "name": w.name, "q": w.qty, "r": w.reason, "by": w.by} for w in wo]
    if want("bills"):
        changed.append("bills")
        since = now() - dt.timedelta(days=settings.STATE_BILL_DAYS)
        data["bills"] = [{
            "no": b.bill_no, "t": iso_z(b.time), "src": b.source, "sub": float(b.subtotal), "disc": float(b.discount), "gst": float(b.gst), "total": float(b.total),
            "by": b.created_by, "cust": b.customer, "ph": b.phone, "pm": b.pay_method, "rcv": fl(b.received), "miss": b.missed,
            "items": [{"id": i.product_id, "name": i.name, "q": i.qty, "price": float(i.price), "cost": fl(i.cost)} for i in b.items.all()],
        } for b in Bill.objects.filter(shop=shop, time__gte=since).order_by("time", "id").prefetch_related("items")]
        rets = list(ReturnRecord.objects.filter(shop=shop).order_by("-time")[:200])[::-1]
        data["rets"] = [{"no": r.bill_no, "t": iso_z(r.time), "total": float(r.total), "by": r.by} for r in rets]
    if want("foot"):
        changed.append("foot")
        since = now() - dt.timedelta(days=settings.STATE_FOOT_DAYS)
        data["foot"] = [{"t": iso_z(t), "d": d, "g": g} for t, d, g in FootEntry.objects.filter(shop=shop, time__gte=since).order_by("time", "id").values_list("time", "direction", "gender")]
    if want("misc"):
        changed.append("misc")
        data["cfg"], data["queue"] = s.cfg, s.queue
        data["dis"] = list(AlertDismissal.objects.filter(shop=shop).values_list("key", flat=True))
        data["audit"] = dict(AuditCount.objects.filter(shop=shop).values_list("product_id", "counted"))
        data["events"] = [{"id": e.pk, "n": e.name, "s": str(e.start), "e": str(e.end)} for e in FestivalEvent.objects.filter(shop=shop).order_by("start", "id")]
    if want("team") and ROLE_RANK[role] >= ROLE_RANK[ROLE_MANAGER]:
        changed.append("team")
        data["team"] = {
            "code": s.code,
            "members": [{"id": m.pk, "email": m.user.email, "role": m.role, "joined": iso_z(m.joined_at)} for m in Membership.objects.filter(shop=shop).select_related("user").order_by("joined_at", "id")],
            "activity": [{"t": iso_z(a.time), "u": a.email, "a": a.action, "d": a.detail} for a in ActivityLog.objects.filter(shop=shop)[:40]],
        }
    return {"role": role, "shop": s.name, "revs": revs, "changed": changed, "data": data}
