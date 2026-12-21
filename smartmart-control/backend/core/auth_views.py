"""Register, log in, log out, join a shop. Normal Django sessions; passwords are hashed by Django (PBKDF2)."""
from django.contrib.auth import authenticate, login, logout
from django.middleware.csrf import get_token
from django.conf import settings
from django.db import transaction
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from . import services as sv
from .models import ROLE_RANK, Membership
from .permissions import LoggedIn, SessionAuth


def me_payload(request):
    u = request.user
    if not u or not u.is_authenticated:
        return {"authenticated": False}
    m = Membership.objects.select_related("shop").filter(user=u).first()
    out = {"authenticated": True, "email": u.email or u.username, "shop": None, "role": None, "poll": settings.POLL_SECONDS}
    if m:
        out["role"] = m.role
        out["shop"] = {"name": m.shop.name, "code": m.shop.code if ROLE_RANK[m.role] >= ROLE_RANK["manager"] else None}
    return out


class Me(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        get_token(request)                      # makes sure the browser holds a CSRF cookie before its first POST
        return Response(me_payload(request))


class _Open(APIView):
    """Endpoints used before login: CSRF is checked by hand because there is no session yet."""
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "auth"

    def initial(self, request, *a, **kw):
        super().initial(request, *a, **kw)
        SessionAuth().enforce_csrf(request)

    @staticmethod
    def data(request):
        return request.data if isinstance(request.data, dict) else {}


class Register(_Open):
    def post(self, request):
        d = self.data(request)
        email = sv.clean_email(d.get("email"))
        mode = "join" if d.get("mode") == "join" else "create"
        if mode == "join" and not sv.find_shop_by_code(d.get("shop_code")):      # check the code first so a typo does not leave a half-made account
            raise sv.ApiError("No shop has that code. Check the code with your shop admin.", 404)
        with transaction.atomic():
            user = sv.create_user(email, d.get("password"))
            if mode == "join":
                sv.join_shop_by_code(user, d.get("shop_code"))
            else:
                sv.create_shop_for(user, d.get("shop_name"))
        login(request._request, user)
        return Response(me_payload(request._request), status=201)


class Login(_Open):
    def post(self, request):
        d = self.data(request)
        email = str(d.get("email") or "").strip().lower()
        user = authenticate(request._request, username=email, password=str(d.get("password") or ""))
        if user is None:
            raise sv.ApiError("Email or password is wrong, or you are not registered.", 400)
        login(request._request, user)
        return Response(me_payload(request._request))


class Logout(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        logout(request._request)
        return Response({"ok": True})


class JoinShop(APIView):
    """For a logged-in user who is not in a shop yet (e.g. removed from one, or created in the Django admin)."""
    permission_classes = [LoggedIn]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "auth"

    def post(self, request):
        d = request.data if isinstance(request.data, dict) else {}
        if Membership.objects.filter(user=request.user).exists():
            raise sv.ApiError("You are already in a shop.", 409)
        with transaction.atomic():
            if d.get("mode") == "join":
                sv.join_shop_by_code(request.user, d.get("shop_code"))
            else:
                sv.create_shop_for(request.user, d.get("shop_name"))
        return Response(me_payload(request._request), status=201)
