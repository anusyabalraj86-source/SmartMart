"""
Who may call which API.

Every shop endpoint:
  1. needs a logged-in session (otherwise 401),
  2. needs the user to belong to a shop (otherwise 403 with code "no_shop"),
  3. needs a high enough role. A view sets  min_role = "manager"  or per HTTP method  min_roles = {"POST": "manager"}.

The view then reads request.shop, request.role and request.user. It can never see another shop's data
because the services always filter by request.shop.
"""
from rest_framework import exceptions
from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import BasePermission

from .models import Membership, ROLE_RANK

ROLE_LABEL = {"admin": "Admin", "manager": "Manager", "staff": "Staff"}


class SessionAuth(SessionAuthentication):
    """Normal Django session login. Unsafe requests must carry the CSRF token (X-CSRFToken header)."""

    def authenticate_header(self, request):
        return "Session"      # makes DRF answer 401 (not 403) when nobody is logged in


class NoShop(exceptions.PermissionDenied):
    default_code = "no_shop"

    def __init__(self):
        super().__init__(detail={"detail": "You have not joined a shop yet.", "code": "no_shop"})


class ShopPermission(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        m = Membership.objects.select_related("shop").filter(user=user).first()
        if m is None:
            raise NoShop()
        request.membership, request.shop, request.role = m, m.shop, m.role
        need = getattr(view, "min_roles", {}).get(request.method) or getattr(view, "min_role", "staff")
        if ROLE_RANK[m.role] < ROLE_RANK[need]:
            raise exceptions.PermissionDenied(
                f"Your role ({ROLE_LABEL[m.role]}) is not allowed to do this. Ask a {ROLE_LABEL[need]} or higher.")
        return True


class LoggedIn(BasePermission):
    """Login required, shop not required (used by the 'create or join a shop' screen)."""

    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated)
