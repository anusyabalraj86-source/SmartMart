import datetime as dt
from pathlib import Path

from django.conf import settings
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.middleware.csrf import get_token
from django.views.decorators.csrf import ensure_csrf_cookie
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from . import prediction, reports
from . import services as sv
from .models import Product
from .util import date_arg, now, today_local


@ensure_csrf_cookie
def csrf_token(request):
    return JsonResponse({"csrfToken": get_token(request)})

@ensure_csrf_cookie
def index(request):
    """Serve the existing SmartMart front-end (index.html) so the app and the API share one address."""
    path = Path(settings.BASE_DIR) / "index.html"
    if not path.exists():
        raise Http404("index.html not found next to the backend folder.")
    r = FileResponse(open(path, "rb"), content_type="text/html; charset=utf-8")
    r["Cache-Control"] = "no-store"
    return r


def bad(msg, code=status.HTTP_400_BAD_REQUEST, **extra):
    return Response({"detail": msg, **extra}, status=code)


def body(request):
    if not isinstance(request.data, dict):
        raise sv.ApiError("Expected a JSON object.")
    return request.data


class ShopView(APIView):
    """Base class: login + shop membership are checked by core.permissions.ShopPermission (the project default)."""
    min_role = "staff"
    min_roles = {}


class ManagerView(ShopView):
    min_role = "manager"


class AdminView(ShopView):
    min_role = "admin"


class Health(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        return Response({"status": "ok", "time": now().isoformat(), "store": settings.STORE_NAME})


# ------------------------------------------------------------------ live data (polling)
class StateView(ShopView):
    """GET /api/state/?p=3&b=7&f=2&m=4&t=1  ->  only the sections whose revision number changed.  No parameters = everything."""

    def get(self, request):
        keys = {"p": "products", "b": "bills", "f": "foot", "m": "misc", "t": "team"}
        known = None
        if any(k in request.query_params for k in keys):
            known = {}
            for k, sec in keys.items():
                try:
                    known[sec] = int(request.query_params.get(k, -1))
                except ValueError:
                    known[sec] = -1
        return Response(sv.build_state(request.shop, request.role, known))


# ------------------------------------------------------------------ products and stock
class ProductList(ShopView):
    def post(self, request):                        # staff may add a product (e.g. one that was just scanned and is not registered)
        p = sv.create_product(request.shop, request.user, body(request))
        return Response({"ok": True, "product": sv.pub_product(p)}, status=201)


class ProductDetail(ManagerView):
    def put(self, request, cid):
        p = sv.update_product(request.shop, request.user, cid, body(request))
        return Response({"ok": True, "product": sv.pub_product(p)})

    def delete(self, request, cid):
        sv.delete_product(request.shop, request.user, cid)
        return Response({"ok": True})


class ProductLookup(ShopView):
    """GET /api/products/lookup/?code=890100100001&code=...  Used by the barcode scanner (camera, USB scanner, manual entry)."""

    def get(self, request):
        p = sv.find_product(request.shop, request.query_params.getlist("code")[:10])
        return Response({"found": bool(p), "product": sv.pub_product(p) if p else None})


class StockReceive(ShopView):
    def post(self, request):
        d = body(request)
        p = sv.receive_stock(request.shop, request.user, d.get("product"), d.get("qty"), d.get("mfg"), d.get("exp"))
        return Response({"ok": True, "name": p.name, "stock": p.stock})


class StockWriteOff(ManagerView):
    def post(self, request):
        d = body(request)
        if d.get("expired_all"):
            return Response({"ok": True, "units": sv.write_off_expired(request.shop, request.user)})
        units, name = sv.write_off(request.shop, request.user, d.get("product"), d.get("qty"), d.get("reason"))
        return Response({"ok": True, "units": units, "name": name})


# ------------------------------------------------------------------ bills
class BillCreate(ShopView):
    def post(self, request):
        b = sv.checkout(request.shop, request.user, body(request))
        return Response({"ok": True, "bill_no": b.bill_no, "total": float(b.total)}, status=201)


class BillImport(ShopView):
    """CSV import and the 'Counter feed' test button. Body: {"source": "...", "bills": [{"no","t","lines":[{"bc","q","price"}]}]}"""

    def post(self, request):
        d = body(request)
        bills = d.get("bills")
        if not isinstance(bills, list) or len(bills) > 5000:
            raise sv.ApiError("Send between 1 and 5000 bills.")
        src = "Counter feed" if d.get("source") == "Counter feed" else "CSV import"
        return Response({"ok": True, **sv.import_bills(request.shop, request.user, [b for b in bills if isinstance(b, dict)], src)})


class BillReturn(ManagerView):
    def post(self, request, no):
        sv.return_bill(request.shop, request.user, no)
        return Response({"ok": True})


# ------------------------------------------------------------------ footfall, settings, alerts, audit, events (managers and admins)
class FootAdd(ManagerView):
    def post(self, request):
        entries = body(request).get("entries")
        if not isinstance(entries, list):
            raise sv.ApiError("Send a list of entries.")
        return Response({"ok": True, "added": sv.add_foot(request.shop, [e for e in entries if isinstance(e, dict)])})


class SettingsView(ManagerView):
    def put(self, request):
        sv.save_settings(request.shop, request.user, body(request))
        return Response({"ok": True})


class AlertDismiss(ManagerView):
    def post(self, request):
        sv.dismiss_alert(request.shop, body(request).get("id"))
        return Response({"ok": True})


class AuditView(ManagerView):
    def put(self, request):
        d = body(request)
        sv.set_audit(request.shop, d.get("product"), d.get("count"))
        return Response({"ok": True})


class EventAdd(ManagerView):
    def post(self, request):
        d = body(request)
        sv.add_event(request.shop, d.get("name"), d.get("start"), d.get("end"))
        return Response({"ok": True}, status=201)


# ------------------------------------------------------------------ team
class MemberAdd(ManagerView):
    def post(self, request):
        d = body(request)
        sv.add_member(request.shop, request.user, request.role, d.get("email"), d.get("password"), d.get("role", "staff"))
        return Response({"ok": True}, status=201)


class MemberDetail(ManagerView):
    min_roles = {"PATCH": "admin"}

    def patch(self, request, mid):
        sv.set_member_role(request.shop, request.user, mid, body(request).get("role"))
        return Response({"ok": True})

    def delete(self, request, mid):
        sv.remove_member(request.shop, request.user, request.role, mid)
        return Response({"ok": True})


class CodeRegenerate(AdminView):
    def post(self, request):
        sv.regenerate_code(request.shop, request.user)
        return Response({"ok": True})


# ------------------------------------------------------------------ whole-shop data (admin)
class DemoLoad(AdminView):
    def post(self, request):
        sv.load_demo(request.shop, request.user)
        return Response({"ok": True})


class DataClear(AdminView):
    def post(self, request):
        sv.clear_data(request.shop, request.user)
        return Response({"ok": True})


class LegacyImport(AdminView):
    def post(self, request):
        sv.import_legacy(request.shop, request.user, body(request))
        return Response({"ok": True})


# ------------------------------------------------------------------ reports (managers and admins, always the caller's own shop)
class StockFlowView(ManagerView):
    def get(self, request):
        qp, today = request.query_params, today_local()
        try:
            t = date_arg(qp.get("to"), today)
            f = date_arg(qp.get("from"), t - dt.timedelta(days=29))
        except ValueError as e:
            return bad(str(e))
        return Response(reports.stock_flow(request.shop, f, t))


class PredictionView(ManagerView):
    def get(self, request):
        qp = request.query_params
        try:
            lead = int(qp.get("lead_time", settings.PRED_LEAD_TIME_DAYS))
            cover = int(qp.get("cover_days", settings.PRED_COVER_DAYS))
        except ValueError:
            return bad("lead_time and cover_days must be whole numbers")
        if not 1 <= lead <= 60 or not 1 <= cover <= 90:
            return bad("lead_time must be 1-60 days and cover_days 1-90 days")
        today = today_local()
        prods, sales, snaps = prediction.load_inputs(request.shop, today)
        return Response(prediction.run_prediction(prods, sales, snaps, today, lead_time=lead, cover_days=cover))


class ReportView(ManagerView):
    def get(self, request, kind):
        qp, today = request.query_params, today_local()
        fmt = qp.get("format", "json")
        if fmt not in ("json", "pdf", "xlsx"):
            return bad("format must be json, pdf or xlsx")
        try:
            t = date_arg(qp.get("to"), today)
            f = date_arg(qp.get("from"), t - dt.timedelta(days=29))
            source = qp.get("source", "auto")
            if source not in ("auto", "esp32", "demo", "app"):
                raise ValueError("source must be auto, esp32, demo or app")
            rep = reports.build(request.shop, kind, f, t, qp.get("q", ""), source)
        except ValueError as e:
            return bad(str(e))
        if fmt == "json":
            return Response(rep)
        name = f"SmartMart_{kind}_report_{f}_to_{t}.{fmt}"
        if fmt == "xlsx":
            body_, ctype = reports.to_xlsx(rep), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        else:
            body_, ctype = reports.to_pdf(rep), "application/pdf"
        r = HttpResponse(body_, content_type=ctype)
        r["Content-Disposition"] = f'attachment; filename="{name}"'
        r["Access-Control-Expose-Headers"] = "Content-Disposition"
        return r
