"""
Automated tests.   Run:  python manage.py test

Part 1 - the original report / prediction / footfall tests (numbers worked out by hand), now run through a logged-in shop.
Part 2 - the new multi-user features: login, roles, shop isolation, shared data, live sync, billing, barcode lookup.
"""
import datetime as dt
import io
import json

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase
from django.utils import timezone

from . import footfall as ff
from . import services as sv
from .models import (ActivityLog, Bill, BillItem, FootEntry, InventorySnapshot, Membership, Product, ReturnRecord, Shop,
                     StockReceipt, WriteOff)
from .util import day_start, parse_any_datetime, today_local

User = get_user_model()
PW = "Str0ng-pass-1"


def iso(day, hour=12, minute=0):
    return (day_start(day) + dt.timedelta(hours=hour, minutes=minute)).astimezone(dt.timezone.utc).isoformat()


class Base(TestCase):
    """Helpers: make users / shops, log in, call the JSON API, put data straight into the database."""

    def mk(self, email, shop=None, role="staff"):
        u = User.objects.create_user(username=email, email=email, password=PW)
        if shop:
            Membership.objects.create(user=u, shop=shop, role=role)
        return u

    def shop_with_admin(self, name="Shop A", email="admin@a.test"):
        shop = Shop.objects.create(name=name)
        return shop, self.mk(email, shop, "admin")

    def client_for(self, email):
        c = Client()
        self.assertTrue(c.login(username=email, password=PW))
        return c

    def api(self, c, method, url, data=None):
        kw = {"data": json.dumps(data), "content_type": "application/json"} if data is not None else {}
        return getattr(c, method)(url, **kw)

    def product(self, shop, cid, name, price=100, cost=60, stock=10, cat="Grocery", mn=0, barcode=None, batches=None):
        b = batches or [{"qty": stock, "mfg": "", "exp": ""}]
        p = Product.objects.create(shop=shop, client_id=cid, name=name, barcode=barcode or cid, category=cat, price=price, cost=cost or None,
                                   reorder_level=mn, stock=sum(x["qty"] for x in b), batches=b)
        InventorySnapshot.objects.create(product=p, date=today_local(), stock=p.stock)
        return p

    def old_bill(self, shop, no, day, items, disc=0, gst=0, hour=12):
        sub = sum(i["q"] * i["price"] for i in items)
        b = Bill.objects.create(shop=shop, bill_no=no, time=parse_any_datetime(iso(day, hour)), source="test", subtotal=sub, discount=disc, gst=gst, total=sub - disc + gst)
        BillItem.objects.bulk_create([BillItem(bill=b, product_id=i["id"], name=i["name"], qty=i["q"], price=i["price"], cost=i.get("cost")) for i in items])
        return b


# =============================================================== PART 1: original features, now per shop
class DeriveCountsTests(TestCase):
    def test_periods(self):
        self.assertEqual([ff.period_of(h) for h in (5, 6, 11, 12, 16, 17, 21, 22, 23, 0)],
                         ["night", "morning", "morning", "afternoon", "afternoon", "evening", "evening", "night", "night", "night"])


class ReportPredictionTests(Base):
    def setUp(self):
        self.shop, self.admin = self.shop_with_admin()
        self.c = self.client_for("admin@a.test")

    def seed(self):
        today = today_local()
        for k in range(1, 21):                      # 20 complete days: 5/day of A, 1/day of C
            d = today - dt.timedelta(days=k)
            self.old_bill(self.shop, f"A{k}", d, [{"id": "A", "name": "Alpha", "q": 5, "price": 100, "cost": 60}, {"id": "C", "name": "Gamma", "q": 1, "price": 50, "cost": 30}])
        self.product(self.shop, "A", "Alpha", 100, 60, 12, mn=2)
        self.product(self.shop, "B", "Beta", 80, 50, 40)
        self.product(self.shop, "C", "Gamma", 50, 30, 200)
        return today

    def test_prediction_hand_calculated(self):
        self.seed()
        j = self.c.get("/api/predictions/?lead_time=3&cover_days=7").json()
        self.assertEqual(j["history"]["days"], 20)
        P = {p["id"]: p for p in j["products"]}
        a = P["A"]
        # Alpha sells exactly 5/day, no variance: forecast 5/day, sigma 0 -> safety stock 0
        self.assertAlmostEqual(a["forecast_daily"], 5.0, places=1)
        self.assertEqual(a["safety_stock"], 0)
        self.assertEqual(a["reorder_point"], 15)              # 5 x 3 lead days
        self.assertEqual(a["target_stock"], 50)               # 5 x (3 + 7)
        self.assertAlmostEqual(a["days_of_cover"], 2.4, places=1)   # 12 / 5
        self.assertEqual(a["status"], "critical")            # runs out (2.4 d) before delivery (3 d)
        self.assertEqual(a["recommended_qty"], 38)            # 50 - 12
        self.assertEqual(a["classification"], "fast")
        self.assertEqual(a["stockout_date"], str(today_local() + dt.timedelta(days=2)))
        self.assertEqual(P["B"]["status"], "no_sales")
        self.assertEqual(P["B"]["recommended_qty"], 0)
        self.assertEqual(P["C"]["classification"], "medium")  # 20 of 120 units = 17% of volume, starts at 83% cumulative
        self.assertTrue(P["C"]["overstock"])                  # 200 stock at 1/day
        self.assertEqual(P["C"]["recommended_qty"], 0)
        self.assertTrue(all(len(p["explanation"]) >= 2 for p in j["products"]))
        self.assertEqual(j["summary"]["reorder_now"], 1)
        j2 = self.c.get("/api/predictions/?lead_time=2&cover_days=7").json()
        a2 = {p["id"]: p for p in j2["products"]}["A"]
        # lead 2: reorder point 5x2=10, target 5x(2+7)=45. 12 > 10 and 2.4 days >= 2 days lead, so not yet critical/reorder: only 'low_soon'
        self.assertEqual((a2["reorder_point"], a2["target_stock"], a2["status"], a2["recommended_qty"]), (10, 45, "low_soon", 0))
        self.assertAlmostEqual(a2["order_in_days"], 0.4, places=1)       # (12 - 10) / 5 per day

    def test_prediction_is_deterministic(self):
        self.seed()
        self.assertEqual(self.c.get("/api/predictions/").json(), self.c.get("/api/predictions/").json())

    def test_prediction_no_sales_and_bad_params(self):
        self.product(self.shop, "A", "Alpha", 100, 60, 5)
        self.assertEqual(self.c.get("/api/predictions/").json()["products"][0]["status"], "no_data")
        self.assertEqual(self.c.get("/api/predictions/?lead_time=0").status_code, 400)
        self.assertEqual(self.c.get("/api/predictions/?lead_time=abc").status_code, 400)

    def test_prediction_expiry_and_stockout_days(self):
        from . import prediction
        today = dt.date(2026, 6, 15)
        daily = [4.0] * 400
        b = [{"qty": 10, "exp": "2026-06-17"}, {"qty": 30, "exp": "2027-06-17"}]
        self.assertEqual(prediction.expiry_risk(b, daily, today), 2)      # 10 expire in 2 days, 8 can be sold -> 2 wasted
        self.assertEqual(prediction.expiry_risk([{"qty": 7, "exp": "2026-06-01"}], daily, today), 7)
        dates = [today - dt.timedelta(days=i) for i in range(20, 0, -1)]
        sales = {"P": {d: 10 for d in dates[10:]}, "Q": {d: 1 for d in dates}}
        snaps = {"P": {d: 0 for d in dates[:10]}}
        r = prediction.run_prediction([{"id": "P", "name": "P", "stock": 50, "reorder_level": 0, "batches": []}], sales, snaps, today)
        self.assertEqual(r["products"][0]["stockout_days_skipped"], 10)
        self.assertAlmostEqual(r["products"][0]["forecast_daily"], 10.0, places=1)

    def test_reports_profit_math_and_files(self):
        d = today_local() - dt.timedelta(days=1)
        # 2 x Alpha @100 (cost 60), discount 20, GST 9: net revenue 180, cost 120, profit 60. GST is not revenue.
        self.old_bill(self.shop, "T1", d, [{"id": "A", "name": "Alpha", "q": 2, "price": 100, "cost": 60}], disc=20, gst=9)
        self.old_bill(self.shop, "T2", d, [{"id": "B", "name": "Beta", "q": 1, "price": 80, "cost": None}])       # no purchase price -> left out of profit
        self.product(self.shop, "A", "Alpha", 100, 60, 18)
        self.product(self.shop, "B", "Beta", 80, 0, 4)
        q = f"from={d}&to={d}"
        j = self.c.get(f"/api/reports/sales/?{q}").json()
        s = {x["label"]: x["value"] for x in j["summary"]}
        self.assertEqual(s["Total revenue (after discount, excl. GST)"], 260.0)
        self.assertEqual(s["Profit (items with purchase price)"], 60.0)
        self.assertEqual(s["GST collected"], 9.0)
        self.assertEqual(j["store"], "Shop A")
        prow = {r["name"]: r for r in j["sheets"][0]["rows"]}
        self.assertEqual((prow["Alpha"]["qty"], prow["Alpha"]["cost"], prow["Alpha"]["price"], prow["Alpha"]["revenue"], prow["Alpha"]["profit"], prow["Alpha"]["stock"]), (2, 60.0, 100.0, 180.0, 60.0, 18))
        self.assertIsNone(prow["Beta"]["profit"])
        self.assertTrue(any("no purchase price" in n for n in j["notes"]))
        pj = self.c.get(f"/api/reports/profit/?{q}").json()
        self.assertEqual({x["label"]: x["value"] for x in pj["summary"]}["Profit margin"], round(100 * 60 / 180, 2))
        other = today_local() - dt.timedelta(days=10)
        self.assertEqual(self.c.get(f"/api/reports/sales/?from={other}&to={other}").json()["sheets"][0]["rows"], [])
        from openpyxl import load_workbook
        for kind in ("sales", "profit", "inventory", "footfall", "stock", "restock", "bills"):
            x = self.c.get(f"/api/reports/{kind}/?{q}&format=xlsx")
            self.assertEqual(x.status_code, 200, kind)
            self.assertIn("attachment", x["Content-Disposition"])
            wb = load_workbook(io.BytesIO(x.content))
            self.assertGreaterEqual(len(wb.sheetnames), 2, kind)
            if kind in ("sales", "profit", "inventory", "footfall"):
                p = self.c.get(f"/api/reports/{kind}/?{q}&format=pdf")
                self.assertEqual(p.status_code, 200, kind)
                self.assertTrue(p.content.startswith(b"%PDF"))
                self.assertGreater(len(p.content), 1500)
        ws = load_workbook(io.BytesIO(self.c.get(f"/api/reports/sales/?{q}&format=xlsx").content))["Product-wise"]
        vals = {r[0].value: [c.value for c in r] for r in ws.iter_rows(min_row=2)}
        self.assertEqual((vals["Alpha"][2], vals["Alpha"][5]), (2, 180.0))
        self.assertEqual(self.c.get("/api/reports/nope/").status_code, 400)
        self.assertEqual(self.c.get("/api/reports/sales/?from=2026-02-30").status_code, 400)
        self.assertEqual(self.c.get("/api/reports/sales/?from=2026-02-02&to=2026-01-01").status_code, 400)

    def test_inventory_report(self):
        today = today_local()
        self.product(self.shop, "A", "Alpha", 100, 60, mn=5, batches=[{"qty": 3, "mfg": "", "exp": ""}, {"qty": 4, "mfg": "", "exp": str(today - dt.timedelta(days=2))}])
        self.product(self.shop, "B", "Beta", 80, 50, 40)
        j = self.c.get(f"/api/reports/inventory/?from={today}&to={today}").json()
        rows = {r["name"]: r for r in j["sheets"][0]["rows"]}
        self.assertEqual((rows["Alpha"]["stock"], rows["Alpha"]["status"], rows["Alpha"]["value_cost"]), (7, "Expired stock", 420.0))
        self.assertEqual(rows["Beta"]["status"], "OK")
        self.assertEqual(j["sheets"][0]["totals"]["stock"], 47)
        self.assertEqual(len(j["sheets"][1]["rows"]), 3)

    def test_stock_flow(self):
        d = today_local()
        self.product(self.shop, "A", "Alpha", 100, 60, 20)
        self.old_bill(self.shop, "S1", d, [{"id": "A", "name": "Alpha", "q": 3, "price": 100}])
        StockReceipt.objects.create(shop=self.shop, product_id="A", name="Alpha", qty=30, time=timezone.now())
        WriteOff.objects.create(shop=self.shop, product_id="A", name="Alpha", qty=2, time=timezone.now(), reason="Damaged")
        r = self.c.get(f"/api/stock-flow/?from={d}&to={d}").json()["rows"][0]
        self.assertEqual((r["sold"], r["restocked"], r["written_off"], r["remaining"]), (3, 30, 2, 20))

    def test_index_served(self):
        r = Client().get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"SmartMart Control", b"".join(r.streaming_content))
        self.assertEqual(Client().get("/api/health/").json()["status"], "ok")


# =============================================================== PART 2: accounts, shops, roles
class AuthTests(Base):
    def reg(self, c=None, **kw):
        body = {"email": "owner@x.test", "password": PW, "mode": "create", "shop_name": "Corner Mart"}
        body.update(kw)
        return self.api(c or Client(), "post", "/api/auth/register/", body)

    def test_register_creates_shop_and_admin(self):
        c = Client()
        r = self.reg(c)
        self.assertEqual(r.status_code, 201, r.content)
        j = r.json()
        self.assertEqual((j["role"], j["shop"]["name"], len(j["shop"]["code"])), ("admin", "Corner Mart", 8))
        me = c.get("/api/auth/me/").json()               # the session cookie works straight away
        self.assertTrue(me["authenticated"])
        self.assertEqual(me["email"], "owner@x.test")
        u = User.objects.get(username="owner@x.test")
        self.assertNotEqual(u.password, PW)               # hashed, never stored as typed
        self.assertTrue(u.password.startswith("pbkdf2_"))

    def test_register_validation(self):
        self.assertEqual(self.reg(email="not-an-email").status_code, 400)
        self.assertEqual(self.reg(email="a b@x.test").status_code, 400)
        for weak in ("short1", "12345678", "password", ""):
            self.assertEqual(self.reg(password=weak).status_code, 400, weak)
        self.assertEqual(User.objects.count(), 0)
        self.assertEqual(self.reg().status_code, 201)
        self.assertEqual(self.reg(email="OWNER@x.test").status_code, 409)         # e-mail is not case sensitive
        self.assertEqual(Shop.objects.count(), 1)

    def test_any_valid_email_works(self):
        for e in ("first.last+tag@sub.example.co.in", "x_y@gmail.com", "someone@my-company.org"):
            self.assertEqual(self.reg(email=e).status_code, 201, e)

    def test_join_with_shop_code_and_bad_code(self):
        shop, _ = self.shop_with_admin()
        r = self.reg(email="new@x.test", mode="join", shop_code=shop.code.lower())
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((r.json()["role"], r.json()["shop"]["name"]), ("staff", "Shop A"))
        self.assertIsNone(r.json()["shop"]["code"])                                # staff cannot read the code
        bad = self.reg(email="typo@x.test", mode="join", shop_code="ZZZZZZZZ")
        self.assertEqual(bad.status_code, 404)
        self.assertFalse(User.objects.filter(username="typo@x.test").exists())     # no half-made account

    def test_login_logout(self):
        self.mk("u@x.test")
        c = Client()
        self.assertEqual(self.api(c, "post", "/api/auth/login/", {"email": "u@x.test", "password": "wrong"}).status_code, 400)
        self.assertEqual(self.api(c, "post", "/api/auth/login/", {"email": "nobody@x.test", "password": PW}).status_code, 400)
        self.assertEqual(self.api(c, "post", "/api/auth/login/", {"email": " U@X.test ", "password": PW}).status_code, 200)
        self.assertEqual(self.api(c, "post", "/api/auth/logout/", {}).status_code, 200)
        self.assertFalse(c.get("/api/auth/me/").json()["authenticated"])

    def test_not_logged_in_is_401(self):
        c = Client()
        for url in ("/api/state/", "/api/predictions/", "/api/reports/sales/"):
            self.assertEqual(c.get(url).status_code, 401, url)
        self.assertEqual(self.api(c, "post", "/api/products/", {"name": "x", "barcode": "1"}).status_code, 401)

    def test_user_without_shop_must_create_or_join(self):
        self.mk("loner@x.test")
        c = self.client_for("loner@x.test")
        r = c.get("/api/state/")
        self.assertEqual((r.status_code, r.json()["code"]), (403, "no_shop"))
        shop, _ = self.shop_with_admin()
        self.assertEqual(self.api(c, "post", "/api/auth/join/", {"mode": "join", "shop_code": "NOPE"}).status_code, 404)
        self.assertEqual(self.api(c, "post", "/api/auth/join/", {"mode": "join", "shop_code": shop.code}).status_code, 201)
        self.assertEqual(c.get("/api/state/").status_code, 200)
        self.assertEqual(self.api(c, "post", "/api/auth/join/", {"mode": "create", "shop_name": "Other"}).status_code, 409)

    def test_csrf_is_enforced(self):
        self.mk("u@x.test")
        c = Client(enforce_csrf_checks=True)
        self.assertEqual(self.api(c, "post", "/api/auth/login/", {"email": "u@x.test", "password": PW}).status_code, 403)      # no token
        c.get("/api/auth/me/")
        tok = c.cookies["csrftoken"].value
        r = c.post("/api/auth/login/", json.dumps({"email": "u@x.test", "password": PW}), content_type="application/json", HTTP_X_CSRFTOKEN=tok)
        self.assertEqual(r.status_code, 200)

    def test_csrf_on_shop_writes(self):
        shop, _ = self.shop_with_admin()
        c = Client(enforce_csrf_checks=True)
        c.get("/api/auth/me/")
        tok = c.cookies["csrftoken"].value
        c.post("/api/auth/login/", json.dumps({"email": "admin@a.test", "password": PW}), content_type="application/json", HTTP_X_CSRFTOKEN=tok)
        tok = c.cookies["csrftoken"].value          # the token is renewed at login
        body = json.dumps({"name": "Rice", "barcode": "111"})
        self.assertEqual(c.post("/api/products/", body, content_type="application/json").status_code, 403)
        self.assertEqual(c.post("/api/products/", body, content_type="application/json", HTTP_X_CSRFTOKEN=tok).status_code, 201)


class SharedShopTests(Base):
    """Two users of one shop see the same data; another shop sees none of it."""

    def setUp(self):
        self.shop, _ = self.shop_with_admin("Shop A", "admin@a.test")
        self.mk("manager@a.test", self.shop, "manager")
        self.mk("staff@a.test", self.shop, "staff")
        self.other, _ = self.shop_with_admin("Shop B", "admin@b.test")
        self.admin, self.manager, self.staff, self.b = (self.client_for(e) for e in ("admin@a.test", "manager@a.test", "staff@a.test", "admin@b.test"))

    def names(self, c):
        return [p["name"] for p in c.get("/api/state/").json()["data"]["products"]]

    def test_everyone_in_the_shop_sees_the_same_products(self):
        r = self.api(self.admin, "post", "/api/products/", {"name": "Rice", "barcode": "8901", "cat": "Grocery", "price": 50, "cost": 40, "min": 3})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(self.names(self.manager), ["Rice"])
        self.assertEqual(self.names(self.staff), ["Rice"])
        self.assertEqual(self.names(self.b), [])                                   # other shop: nothing
        self.api(self.staff, "post", "/api/products/", {"name": "Dal", "barcode": "8902", "price": 70})
        self.assertEqual(sorted(self.names(self.admin)), ["Dal", "Rice"])

    def test_other_shop_cannot_touch_my_data(self):
        pid = self.api(self.admin, "post", "/api/products/", {"name": "Rice", "barcode": "8901", "price": 50}).json()["product"]["id"]
        self.assertEqual(self.api(self.b, "put", f"/api/products/{pid}/", {"name": "Hacked", "barcode": "8901"}).status_code, 404)
        self.assertEqual(self.api(self.b, "delete", f"/api/products/{pid}/").status_code, 404)
        self.assertEqual(self.api(self.b, "post", "/api/stock/receive/", {"product": pid, "qty": 5}).status_code, 404)
        self.assertEqual(self.api(self.b, "post", "/api/bills/", {"items": [{"id": pid, "q": 1}]}).status_code, 409)
        self.assertFalse(self.b.get("/api/products/lookup/?code=8901").json()["found"])
        self.assertEqual(Product.objects.get(client_id=pid).name, "Rice")
        same = self.api(self.b, "post", "/api/products/", {"name": "Their rice", "barcode": "8901", "price": 9})     # same barcode is fine in another shop
        self.assertEqual(same.status_code, 201)

    def test_reports_are_per_shop(self):
        d = today_local()
        self.product(self.shop, "A", "Alpha")
        self.old_bill(self.shop, "X1", d, [{"id": "A", "name": "Alpha", "q": 2, "price": 100}])
        mine = self.admin.get(f"/api/reports/bills/?from={d}&to={d}").json()
        theirs = self.b.get(f"/api/reports/bills/?from={d}&to={d}").json()
        self.assertEqual({x["label"]: x["value"] for x in mine["summary"]}["Bills"], 1)
        self.assertEqual({x["label"]: x["value"] for x in theirs["summary"]}["Bills"], 0)
        self.assertEqual(self.b.get("/api/predictions/").json()["products"], [])

    def test_live_sync_revisions(self):
        s0 = self.staff.get("/api/state/").json()
        self.assertEqual(set(s0["changed"]), {"products", "bills", "foot", "misc"})            # staff never receive the team section
        q = "p={products}&b={bills}&f={foot}&m={misc}".format(**s0["revs"])
        self.assertEqual(self.staff.get(f"/api/state/?{q}").json()["changed"], [])               # nothing changed: tiny answer
        self.api(self.admin, "post", "/api/products/", {"name": "Rice", "barcode": "1", "price": 5})
        s1 = self.staff.get(f"/api/state/?{q}").json()
        self.assertEqual(s1["changed"], ["products"])                                            # only what changed is sent
        self.assertEqual(s1["data"]["products"][0]["name"], "Rice")
        pid = s1["data"]["products"][0]["id"]
        self.api(self.staff, "post", "/api/stock/receive/", {"product": pid, "qty": 10})
        q2_ = "p={products}&b={bills}&f={foot}&m={misc}".format(**s1["revs"])
        self.assertEqual(self.admin.get(f"/api/state/?{q2_}").json()["data"]["products"][0]["batches"][0]["qty"], 10)
        self.api(self.staff, "post", "/api/bills/", {"items": [{"id": pid, "q": 4}]})
        s2 = self.admin.get(f"/api/state/?{q2_}").json()
        self.assertTrue({"products", "bills"} <= set(s2["changed"]))
        self.assertEqual(sum(b["qty"] for b in s2["data"]["products"][0]["batches"]), 6)
        self.assertEqual(len(s2["data"]["bills"]), 1)

    def test_state_has_the_shape_the_front_end_uses(self):
        self.product(self.shop, "A", "Alpha", 100, 60, 5, mn=2)
        d = self.admin.get("/api/state/").json()["data"]
        self.assertEqual(d["products"][0], {"id": "A", "name": "Alpha", "barcode": "A", "cat": "Grocery", "price": 100.0, "cost": 60.0, "min": 2, "batches": [{"qty": 5, "mfg": "", "exp": ""}]})
        self.assertEqual(d["cfg"], {"exp": 15, "nosale": 14, "queue": 8, "gst": 5})
        for k in ("bills", "rets", "foot", "wo", "dis", "audit", "events", "queue", "team"):
            self.assertIn(k, d)

    def test_role_matrix(self):
        pid = self.api(self.admin, "post", "/api/products/", {"name": "Rice", "barcode": "1", "price": 100}).json()["product"]["id"]
        self.api(self.admin, "post", "/api/stock/receive/", {"product": pid, "qty": 20})
        bill = self.api(self.staff, "post", "/api/bills/", {"items": [{"id": pid, "q": 1}]})
        self.assertEqual(bill.status_code, 201)                                                    # staff can bill and receive stock
        self.assertEqual(self.api(self.staff, "post", "/api/stock/receive/", {"product": pid, "qty": 1}).status_code, 200)
        no = bill.json()["bill_no"]
        forbidden = [("put", f"/api/products/{pid}/", {"name": "x", "barcode": "1"}), ("delete", f"/api/products/{pid}/", None),
                     ("post", "/api/stock/writeoff/", {"product": pid, "qty": 1, "reason": "Damaged"}), ("post", f"/api/bills/{no}/return/", {}),
                     ("post", "/api/foot/", {"entries": []}), ("put", "/api/settings/", {"queue": 3}), ("post", "/api/alerts/dismiss/", {"id": "x"}),
                     ("put", "/api/audit/", {"product": pid, "count": 3}), ("post", "/api/events/", {"name": "x", "start": "2026-01-01", "end": "2026-01-02"}),
                     ("post", "/api/team/members/", {"email": "n@x.test", "password": PW, "role": "staff"}), ("post", "/api/team/regenerate-code/", {}),
                     ("post", "/api/data/demo/", {}), ("post", "/api/data/clear/", {}), ("post", "/api/data/import-legacy/", {}),
                     ("get", "/api/predictions/", None), ("get", "/api/reports/sales/", None), ("get", "/api/stock-flow/", None)]
        for m, url, body in forbidden:
            self.assertEqual(self.api(self.staff, m, url, body).status_code, 403, f"staff {m} {url}")
        for m, url, body in [("post", "/api/team/regenerate-code/", {}), ("post", "/api/data/demo/", {}), ("post", "/api/data/clear/", {}), ("post", "/api/data/import-legacy/", {})]:
            self.assertEqual(self.api(self.manager, m, url, body).status_code, 403, f"manager {m} {url}")
        self.assertEqual(self.api(self.manager, "put", f"/api/products/{pid}/", {"name": "Rice 2", "barcode": "1", "price": 105}).status_code, 200)
        self.assertEqual(self.api(self.manager, "post", "/api/stock/writeoff/", {"product": pid, "qty": 1, "reason": "Damaged"}).status_code, 200)
        self.assertEqual(self.api(self.manager, "post", f"/api/bills/{no}/return/", {}).status_code, 200)
        self.assertEqual(self.manager.get("/api/predictions/").status_code, 200)
        self.assertEqual(self.api(self.manager, "put", "/api/settings/", {"queue": 3}).status_code, 200)
        self.assertEqual(self.api(self.manager, "delete", f"/api/products/{pid}/").status_code, 200)


class TeamTests(Base):
    def setUp(self):
        self.shop, self.adm = self.shop_with_admin()
        self.mgr_u = self.mk("manager@a.test", self.shop, "manager")
        self.stf_u = self.mk("staff@a.test", self.shop, "staff")
        self.admin, self.manager, self.staff = (self.client_for(e) for e in ("admin@a.test", "manager@a.test", "staff@a.test"))
        self.mid = {m.user.email: m.pk for m in Membership.objects.filter(shop=self.shop)}

    def test_admin_adds_any_role_manager_only_staff(self):
        for role in ("staff", "manager", "admin"):
            r = self.api(self.admin, "post", "/api/team/members/", {"email": f"{role}1@a.test", "password": PW, "role": role})
            self.assertEqual(r.status_code, 201, r.content)
            self.assertEqual(Membership.objects.get(user__username=f"{role}1@a.test").role, role)
        self.assertEqual(self.api(self.manager, "post", "/api/team/members/", {"email": "s2@a.test", "password": PW, "role": "staff"}).status_code, 201)
        self.assertEqual(self.api(self.manager, "post", "/api/team/members/", {"email": "m2@a.test", "password": PW, "role": "manager"}).status_code, 403)
        self.assertEqual(self.api(self.manager, "post", "/api/team/members/", {"email": "a2@a.test", "password": PW, "role": "admin"}).status_code, 403)
        self.assertEqual(self.api(self.admin, "post", "/api/team/members/", {"email": "s2@a.test", "password": PW}).status_code, 409)     # already registered
        self.assertEqual(self.api(self.admin, "post", "/api/team/members/", {"email": "weak@a.test", "password": "123"}).status_code, 400)

    def test_change_roles_and_last_admin_is_protected(self):
        self.assertEqual(self.api(self.manager, "patch", f"/api/team/members/{self.mid['staff@a.test']}/", {"role": "manager"}).status_code, 403)
        self.assertEqual(self.api(self.admin, "patch", f"/api/team/members/{self.mid['staff@a.test']}/", {"role": "manager"}).status_code, 200)
        self.assertEqual(self.api(self.admin, "patch", f"/api/team/members/{self.mid['staff@a.test']}/", {"role": "boss"}).status_code, 400)
        self.assertEqual(self.api(self.admin, "patch", f"/api/team/members/{self.mid['admin@a.test']}/", {"role": "staff"}).status_code, 409)
        self.assertEqual(self.api(self.admin, "delete", f"/api/team/members/{self.mid['admin@a.test']}/").status_code, 409)
        self.api(self.admin, "patch", f"/api/team/members/{self.mid['manager@a.test']}/", {"role": "admin"})
        self.assertEqual(self.api(self.admin, "patch", f"/api/team/members/{self.mid['admin@a.test']}/", {"role": "staff"}).status_code, 200)

    def test_role_change_takes_effect_on_the_next_request(self):
        self.assertEqual(self.staff.get("/api/predictions/").status_code, 403)
        self.api(self.admin, "patch", f"/api/team/members/{self.mid['staff@a.test']}/", {"role": "manager"})
        self.assertEqual(self.staff.get("/api/predictions/").status_code, 200)

    def test_remove_members(self):
        self.assertEqual(self.api(self.manager, "delete", f"/api/team/members/{self.mid['admin@a.test']}/").status_code, 403)
        self.assertEqual(self.api(self.manager, "delete", f"/api/team/members/{self.mid['staff@a.test']}/").status_code, 200)
        self.assertEqual(self.staff.get("/api/state/").json()["code"], "no_shop")           # removed users lose access at once
        other, _ = self.shop_with_admin("Shop B", "admin@b.test")
        b = self.client_for("admin@b.test")
        self.assertEqual(self.api(b, "delete", f"/api/team/members/{self.mid['manager@a.test']}/").status_code, 404)     # cannot reach another shop's members

    def test_regenerate_code_and_activity_log(self):
        old = self.shop.code
        self.assertEqual(self.api(self.admin, "post", "/api/team/regenerate-code/", {}).status_code, 200)
        self.shop.refresh_from_db()
        self.assertNotEqual(self.shop.code, old)
        self.assertEqual(self.api(Client(), "post", "/api/auth/register/", {"email": "late@x.test", "password": PW, "mode": "join", "shop_code": old}).status_code, 404)
        team = self.manager.get("/api/state/").json()["data"]["team"]
        self.assertEqual(team["code"], self.shop.code)
        self.assertEqual({m["email"]: m["role"] for m in team["members"]}, {"admin@a.test": "admin", "manager@a.test": "manager", "staff@a.test": "staff"})
        self.assertTrue(any("Shop code changed" in a["d"] for a in team["activity"]))


# =============================================================== PART 2b: products, scanner lookup, stock, billing
class ProductAndStockTests(Base):
    def setUp(self):
        self.shop, _ = self.shop_with_admin()
        self.mk("staff@a.test", self.shop, "staff")
        self.c, self.s = self.client_for("admin@a.test"), self.client_for("staff@a.test")

    def add(self, **kw):
        body = {"name": "Rice", "barcode": "8901", "cat": "Grocery", "price": 50, "cost": 40, "min": 3}
        body.update(kw)
        return self.api(self.c, "post", "/api/products/", body)

    def test_create_validation_and_duplicate_barcodes(self):
        self.assertEqual(self.add().status_code, 201)
        self.assertEqual(self.add(name="  ").status_code, 400)
        self.assertEqual(self.add(barcode="").status_code, 400)
        self.assertEqual(self.add(price=-1).status_code, 400)
        self.assertEqual(self.add(name="Other").status_code, 409)                          # same barcode
        self.assertEqual(self.add(name="Other", barcode="08901").status_code, 409)         # same barcode with a leading zero
        self.assertEqual(self.add(name="Ok", barcode="8902").status_code, 201)
        self.assertEqual(Product.objects.filter(shop=self.shop).count(), 2)

    def test_edit_and_delete(self):
        pid = self.add().json()["product"]["id"]
        r = self.api(self.c, "put", f"/api/products/{pid}/", {"name": "Basmati", "barcode": "8901", "cat": "Rice", "price": 60, "cost": 0, "min": 4})
        self.assertEqual((r.status_code, r.json()["product"]["name"], r.json()["product"]["cost"], r.json()["product"]["min"]), (200, "Basmati", None, 4))
        self.add(name="Dal", barcode="8902")
        self.assertEqual(self.api(self.c, "put", f"/api/products/{pid}/", {"name": "Basmati", "barcode": "8902"}).status_code, 409)
        self.assertEqual(self.api(self.c, "delete", f"/api/products/{pid}/").status_code, 200)
        self.assertEqual(self.api(self.c, "delete", f"/api/products/{pid}/").status_code, 404)

    def test_barcode_lookup_for_scanner(self):
        self.add()
        look = lambda *codes: self.s.get("/api/products/lookup/?" + "&".join(f"code={c}" for c in codes)).json()
        self.assertEqual(look("8901")["product"]["name"], "Rice")
        self.assertEqual(look("08901")["product"]["name"], "Rice")                  # camera added a leading zero
        self.assertEqual(look("junk", "8901")["product"]["name"], "Rice")           # several candidates from a QR code
        pid = Product.objects.get().client_id
        self.assertEqual(look(pid)["product"]["name"], "Rice")                      # QR code holding the product id
        r = look("999999")
        self.assertEqual((r["found"], r["product"]), (False, None))
        self.assertFalse(look()["found"])

    def test_receive_stock_and_batches(self):
        pid = self.add().json()["product"]["id"]
        self.assertEqual(self.api(self.s, "post", "/api/stock/receive/", {"product": pid, "qty": 0}).status_code, 400)
        self.assertEqual(self.api(self.s, "post", "/api/stock/receive/", {"product": pid, "qty": 5, "exp": "31-12-2030"}).status_code, 400)
        r = self.api(self.s, "post", "/api/stock/receive/", {"product": pid, "qty": 12, "mfg": "2026-01-01", "exp": "2027-01-01"})
        self.assertEqual((r.status_code, r.json()["stock"]), (200, 12))
        p = Product.objects.get(client_id=pid)
        self.assertEqual(p.batches, [{"qty": 12, "mfg": "2026-01-01", "exp": "2027-01-01"}])
        rc = StockReceipt.objects.get()
        self.assertEqual((rc.qty, rc.by), (12, "staff@a.test"))

    def test_write_off_fifo_and_expired(self):
        today = today_local()
        p = self.product(self.shop, "A", "Alpha", batches=[{"qty": 5, "mfg": "", "exp": str(today - dt.timedelta(days=3))}, {"qty": 6, "mfg": "", "exp": str(today + dt.timedelta(days=30))}])
        r = self.api(self.c, "post", "/api/stock/writeoff/", {"product": "A", "qty": 99, "reason": "Expired"})
        self.assertEqual(r.json()["units"], 5)                                      # only the expired batch, never fresh stock
        self.assertEqual(self.api(self.c, "post", "/api/stock/writeoff/", {"product": "A", "qty": 1, "reason": "Expired"}).status_code, 409)
        self.assertEqual(self.api(self.c, "post", "/api/stock/writeoff/", {"product": "A", "qty": 2, "reason": "Damaged"}).json()["units"], 2)
        p.refresh_from_db()
        self.assertEqual(p.stock, 4)
        q = self.product(self.shop, "B", "Beta", batches=[{"qty": 3, "mfg": "", "exp": str(today - dt.timedelta(days=1))}])
        self.assertEqual(self.api(self.c, "post", "/api/stock/writeoff/", {"expired_all": True}).json()["units"], 3)
        q.refresh_from_db()
        self.assertEqual(q.stock, 0)
        self.assertEqual(WriteOff.objects.count(), 3)


class BillingTests(Base):
    def setUp(self):
        self.shop, _ = self.shop_with_admin()
        self.mk("staff@a.test", self.shop, "staff")
        self.c, self.s = self.client_for("admin@a.test"), self.client_for("staff@a.test")
        self.p = self.product(self.shop, "A", "Alpha", 100, 60, batches=[{"qty": 5, "mfg": "", "exp": "2030-01-01"}, {"qty": 5, "mfg": "", "exp": "2029-01-01"}])

    def sell(self, c, items, **kw):
        return self.api(c, "post", "/api/bills/", {"items": items, **kw})

    def test_totals_stock_and_receipt_fields(self):
        r = self.sell(self.s, [{"id": "A", "q": 7}], disc=10, customer="Asha", phone="999", payment_method="Cash", received=1000)
        self.assertEqual(r.status_code, 201, r.content)
        b = Bill.objects.get()
        # 7 x 100 = 700, 10% discount = 70, GST 5% of 630 = 31.50, total 661.50
        self.assertEqual((b.subtotal, b.discount, b.gst, b.total, b.received), (700, 70, 31.5, 661.5, 1000))
        self.assertEqual((b.bill_no, b.customer, b.phone, b.pay_method, b.created_by, b.source), ("INV0000001", "Asha", "999", "Cash", "staff@a.test", "Billing counter"))
        it = b.items.get()
        self.assertEqual((it.qty, it.price, it.cost), (7, 100, 60))
        self.p.refresh_from_db()
        # earliest expiry (2029) sold first: 5 from it, then 2 from the 2030 batch
        self.assertEqual({x["exp"]: x["qty"] for x in self.p.batches}, {"2029-01-01": 0, "2030-01-01": 3})
        self.assertEqual(self.p.stock, 3)
        self.assertEqual(InventorySnapshot.objects.get(product=self.p, date=today_local()).stock, 3)
        st = self.c.get("/api/state/").json()["data"]["bills"][0]                       # what the other users' screens receive
        self.assertEqual((st["no"], st["total"], st["sub"], st["disc"], st["gst"], st["pm"], st["by"]), ("INV0000001", 661.5, 700.0, 70.0, 31.5, "Cash", "staff@a.test"))

    def test_out_of_stock_changes_nothing(self):
        r = self.sell(self.c, [{"id": "A", "q": 11}])
        self.assertEqual(r.status_code, 409)
        self.assertIn("Only 10 of Alpha", r.json()["detail"])
        self.assertEqual((Bill.objects.count(), Product.objects.get().stock), (0, 10))
        self.assertEqual(self.sell(self.c, []).status_code, 400)
        self.assertEqual(self.sell(self.c, [{"id": "A", "q": 0}]).status_code, 400)
        self.assertEqual(self.sell(self.c, [{"id": "NOPE", "q": 1}]).status_code, 409)

    def test_two_counters_cannot_sell_the_same_last_units(self):
        self.assertEqual(self.sell(self.c, [{"id": "A", "q": 8}]).status_code, 201)       # counter 1
        r = self.sell(self.s, [{"id": "A", "q": 8}])                                      # counter 2 still shows 10 in stock on screen
        self.assertEqual(r.status_code, 409)
        self.assertEqual((Bill.objects.count(), Product.objects.get().stock), (1, 2))

    def test_duplicate_lines_are_merged_and_checked_together(self):
        self.assertEqual(self.sell(self.c, [{"id": "A", "q": 6}, {"id": "A", "q": 6}]).status_code, 409)
        self.assertEqual(self.sell(self.c, [{"id": "A", "q": 3}, {"id": "A", "q": 2}]).status_code, 201)
        self.assertEqual(Bill.objects.get().items.get().qty, 5)

    def test_retry_with_same_reference_does_not_sell_twice(self):
        a = self.sell(self.c, [{"id": "A", "q": 2}], client_ref="r-1")
        b = self.sell(self.c, [{"id": "A", "q": 2}], client_ref="r-1")
        self.assertEqual((a.json()["bill_no"], b.json()["bill_no"]), ("INV0000001", "INV0000001"))
        self.assertEqual((Bill.objects.count(), Product.objects.get().stock), (1, 8))
        self.assertEqual(self.sell(self.c, [{"id": "A", "q": 1}], client_ref="r-2").json()["bill_no"], "INV0000002")

    def test_cash_must_cover_total_other_methods_pay_exactly(self):
        self.assertEqual(self.sell(self.c, [{"id": "A", "q": 1}], payment_method="Cash", received=50).status_code, 400)
        self.assertEqual(Bill.objects.count(), 0)
        self.assertEqual(self.sell(self.c, [{"id": "A", "q": 1}], payment_method="UPI", received=1).status_code, 201)
        self.assertEqual(Bill.objects.get().received, 105)
        self.assertEqual(self.sell(self.c, [{"id": "A", "q": 1}], disc=500).status_code, 201)        # discount is clamped to 100%
        self.assertEqual(Bill.objects.order_by("-id").first().total, 0)

    def test_gst_follows_shop_setting(self):
        self.api(self.c, "put", "/api/settings/", {"cfg": {"exp": 15, "nosale": 14, "queue": 8, "gst": 18}})
        self.sell(self.c, [{"id": "A", "q": 1}])
        self.assertEqual((Bill.objects.get().gst, Bill.objects.get().total), (18, 118))

    def test_return_puts_items_back_and_removes_the_sale(self):
        no = self.sell(self.s, [{"id": "A", "q": 4}]).json()["bill_no"]
        self.assertEqual(self.api(self.s, "post", f"/api/bills/{no}/return/", {}).status_code, 403)     # staff cannot return
        self.assertEqual(self.api(self.c, "post", f"/api/bills/{no}/return/", {}).status_code, 200)
        self.assertEqual((Bill.objects.count(), Product.objects.get().stock, ReturnRecord.objects.get().bill_no), (0, 10, no))
        self.assertEqual(self.api(self.c, "post", f"/api/bills/{no}/return/", {}).status_code, 404)
        self.assertEqual(self.c.get("/api/state/").json()["data"]["rets"][0]["by"], "admin@a.test")

    def test_import_csv_counter_feed(self):
        self.product(self.shop, "B", "Beta", 80, 0, 10)
        bills = [{"no": "B1", "t": "2026-03-01T10:00:00Z", "lines": [{"bc": "A", "q": 2, "price": 100}, {"bc": "B", "q": 1, "price": 0}]},
                 {"no": "B1", "t": "2026-03-01T10:00:00Z", "lines": [{"bc": "A", "q": 1}]},              # repeated number -> skipped
                 {"no": "B2", "lines": [{"bc": "unknown", "q": 1}]},                                      # nothing matches -> skipped
                 {"no": "B3 bad/chars", "lines": [{"bc": "A", "q": 1, "price": 90}]}]
        r = self.api(self.s, "post", "/api/bills/import/", {"bills": bills}).json()
        self.assertEqual((r["ok"], r["dup"], r["none"]), (2, 1, 1))
        self.assertEqual(Bill.objects.get(bill_no="B1").total, 280)                                      # 2 x 100 + 1 x price of Beta (80)
        self.assertTrue(Bill.objects.filter(bill_no="B3badchars").exists())
        self.assertEqual((Product.objects.get(client_id="A").stock, Product.objects.get(client_id="B").stock), (7, 9))
        self.assertEqual(Bill.objects.get(bill_no="B1").source, "CSV import")
        self.assertEqual(self.api(self.s, "post", "/api/bills/import/", {"source": "Counter feed", "bills": [{"no": "C1", "lines": [{"bc": "A", "q": 1}]}]}).status_code, 200)
        self.assertEqual(Bill.objects.get(bill_no="C1").source, "Counter feed")


class OtherEndpointTests(Base):
    def setUp(self):
        self.shop, _ = self.shop_with_admin()
        self.c = self.client_for("admin@a.test")

    def test_footfall(self):
        r = self.api(self.c, "post", "/api/foot/", {"entries": [{"t": "2026-03-01T10:00:00Z", "d": "in", "g": "male"}, {"t": "2026-03-01T10:05:00Z", "d": "out", "g": "weird"},
                                                               {"t": "bad", "d": "in"}, {"t": "2026-03-01T10:00:00Z", "d": "sideways"}]})
        self.assertEqual(r.json()["added"], 2)
        self.assertEqual(sorted(FootEntry.objects.values_list("gender", flat=True)), ["male", "unknown"])
        self.assertEqual(self.api(self.c, "post", "/api/foot/", {"entries": "x"}).status_code, 400)

    def test_settings_dismissals_audit_events(self):
        self.product(self.shop, "A", "Alpha")
        self.api(self.c, "put", "/api/settings/", {"cfg": {"exp": 99999, "nosale": -5, "queue": 4, "gst": 250}, "queue": 7})
        self.shop.refresh_from_db()
        self.assertEqual((self.shop.cfg, self.shop.queue), ({"exp": 3650, "nosale": 0, "queue": 4, "gst": 100}, 7))
        self.api(self.c, "put", "/api/settings/", {"cfg": {"exp": 10, "nosale": 20, "queue": 5, "gst": 12.5}})
        self.shop.refresh_from_db()
        self.assertEqual(self.shop.cfg["gst"], 12.5)
        self.api(self.c, "post", "/api/alerts/dismiss/", {"id": "low:A:3"})
        self.api(self.c, "post", "/api/alerts/dismiss/", {"id": "low:A:3"})
        self.api(self.c, "put", "/api/audit/", {"product": "A", "count": 9})
        self.assertEqual(self.api(self.c, "post", "/api/events/", {"name": "Diwali", "start": "2026-11-01", "end": "2026-11-03"}).status_code, 201)
        self.assertEqual(self.api(self.c, "post", "/api/events/", {"name": "Bad", "start": "2026-11-05", "end": "2026-11-03"}).status_code, 400)
        self.assertEqual(self.api(self.c, "post", "/api/events/", {"name": "", "start": "2026-11-01", "end": "2026-11-03"}).status_code, 400)
        d = self.c.get("/api/state/").json()["data"]
        self.assertEqual((d["dis"], d["audit"], d["queue"], [e["n"] for e in d["events"]]), (["low:A:3"], {"A": 9}, 7, ["Diwali"]))
        self.api(self.c, "put", "/api/audit/", {"product": "A", "count": ""})
        self.assertEqual(self.c.get("/api/state/").json()["data"]["audit"], {})

    def test_demo_and_clear(self):
        self.assertEqual(self.api(self.c, "post", "/api/data/demo/", {}).status_code, 200)
        d = self.c.get("/api/state/").json()["data"]
        self.assertEqual((len(d["products"]), len(d["bills"]), d["queue"], len(d["events"])), (6, 34, 3, 1))
        self.assertTrue(len(d["foot"]) > 200)
        self.assertEqual(d["products"][0]["batches"][0]["qty"] + sum(i["q"] for b in d["bills"] for i in b["items"] if i["id"] == d["products"][0]["id"]),
                         StockReceipt.objects.get(product_id=d["products"][0]["id"]).qty)
        j = self.c.get("/api/predictions/").json()                                            # the demo works with Stock AI and reports
        self.assertEqual(len(j["products"]), 6)
        self.assertEqual(self.api(self.c, "post", "/api/data/demo/", {}).status_code, 200)    # loading twice replaces, never doubles
        self.assertEqual(Product.objects.filter(shop=self.shop).count(), 6)
        self.assertEqual(self.api(self.c, "post", "/api/data/clear/", {}).status_code, 200)
        d = self.c.get("/api/state/").json()["data"]
        self.assertEqual((d["products"], d["bills"], d["foot"], d["queue"]), ([], [], [], 0))

    def test_demo_clear_do_not_touch_other_shops(self):
        other, _ = self.shop_with_admin("Shop B", "admin@b.test")
        self.product(other, "Z", "Zed")
        self.api(self.c, "post", "/api/data/demo/", {})
        self.api(self.c, "post", "/api/data/clear/", {})
        self.assertEqual(list(Product.objects.filter(shop=other).values_list("name", flat=True)), ["Zed"])

    def test_import_old_browser_data(self):
        ago = lambda days: sv.iso_z(timezone.now() - dt.timedelta(days=days))
        old = {"products": [{"id": "p1", "name": "Rice", "barcode": "111", "cat": "Grocery", "price": 50, "cost": 40, "min": 2, "batches": [{"qty": 8, "mfg": "", "exp": "2030-01-01"}]}],
               "bills": [{"no": "INV1", "t": ago(2), "src": "Billing counter", "sub": 100, "disc": 10, "gst": 4.5, "total": 94.5, "by": "old@x.test", "pm": "UPI", "rcv": 94.5,
                          "items": [{"id": "p1", "name": "Rice", "q": 2, "price": 50, "cost": 40}]}],
               "foot": [{"t": ago(2), "d": "in", "g": "male"}], "events": [{"n": "Sale", "s": "2026-03-01", "e": "2026-03-02"}],
               "wo": [{"t": ago(1), "pid": "p1", "name": "Rice", "q": 1, "r": "Damaged", "by": "old@x.test"}],
               "rc": [{"id": "r1", "t": ago(3), "pid": "p1", "name": "Rice", "q": 10}], "dis": ["low:p1:2"], "audit": {"p1": 7},
               "cfg": {"exp": 20, "nosale": 10, "queue": 6, "gst": 12}, "queue": 2}
        r = self.api(self.c, "post", "/api/data/import-legacy/", old)
        self.assertEqual(r.status_code, 200, r.content)
        d = self.c.get("/api/state/").json()["data"]
        self.assertEqual((d["products"][0]["id"], d["products"][0]["batches"][0]["qty"]), ("p1", 8))
        self.assertEqual((d["bills"][0]["no"], d["bills"][0]["total"], d["bills"][0]["items"][0]["id"], d["bills"][0]["pm"]), ("INV1", 94.5, "p1", "UPI"))
        self.assertEqual((len(d["foot"]), d["events"][0]["n"], d["wo"][0]["r"], d["dis"], d["audit"], d["cfg"], d["queue"]),
                         (1, "Sale", "Damaged", ["low:p1:2"], {"p1": 7}, {"exp": 20, "nosale": 10, "queue": 6, "gst": 12}, 2))
        self.assertEqual(self.api(self.c, "post", "/api/data/import-legacy/", old).status_code, 409)     # never into a shop that has data
        self.assertEqual(Bill.objects.count(), 1)


# =============================================================== PART 3: upgrading a database that already has data
class UpgradeTests(TransactionTestCase):
    def test_old_single_store_data_moves_into_a_shop_the_first_admin_adopts(self):
        ex = MigrationExecutor(connection)
        ex.migrate([("core", "0002_stockreceipt_writeoff_remove_sensorevent_sensor_and_more")])
        old = ex.loader.project_state([("core", "0002_stockreceipt_writeoff_remove_sensorevent_sensor_and_more")]).apps
        old.get_model("core", "Product").objects.create(client_id="p1", name="Old rice", price=10, stock=4, batches=[{"qty": 4, "mfg": "", "exp": ""}])
        old.get_model("core", "Bill").objects.create(bill_no="OLD1", time=timezone.now(), total=10)
        old.get_model("core", "FootEntry").objects.create(time=timezone.now(), direction="in")
        ex = MigrationExecutor(connection)
        ex.migrate(ex.loader.graph.leaf_nodes())
        shop = Shop.objects.get()
        self.assertTrue(shop.unclaimed)
        self.assertEqual((Product.objects.get().shop_id, Bill.objects.get().shop_id, FootEntry.objects.get().shop_id), (shop.pk, shop.pk, shop.pk))
        r = Client().post("/api/auth/register/", json.dumps({"email": "boss@x.test", "password": PW, "mode": "create", "shop_name": "Boss Store"}), content_type="application/json")
        self.assertEqual(r.status_code, 201)
        shop.refresh_from_db()
        self.assertEqual((shop.unclaimed, shop.name, Shop.objects.count()), (False, "Boss Store", 1))      # adopted, not duplicated
        self.assertEqual(Membership.objects.get().role, "admin")
        r2 = Client().post("/api/auth/register/", json.dumps({"email": "second@x.test", "password": PW, "mode": "create", "shop_name": "Second"}), content_type="application/json")
        self.assertEqual(Shop.objects.count(), 2)                                                           # the next admin gets a fresh, empty shop
