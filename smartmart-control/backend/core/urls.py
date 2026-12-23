from django.urls import path

from . import auth_views as av
from . import views as v

urlpatterns = [
    path("csrf/", v.csrf_token),
    path("health/", v.Health.as_view()),

    # accounts
    path("auth/me/", av.Me.as_view()),
    path("auth/register/", av.Register.as_view()),
    path("auth/login/", av.Login.as_view()),
    path("auth/logout/", av.Logout.as_view()),
    path("auth/join/", av.JoinShop.as_view()),

    # live shared data
    path("state/", v.StateView.as_view()),

    # products, barcode lookup, stock
    path("products/", v.ProductList.as_view()),
    path("products/lookup/", v.ProductLookup.as_view()),
    path("products/<str:cid>/", v.ProductDetail.as_view()),
    path("stock/receive/", v.StockReceive.as_view()),
    path("stock/writeoff/", v.StockWriteOff.as_view()),

    # billing
    path("bills/", v.BillCreate.as_view()),
    path("bills/import/", v.BillImport.as_view()),
    path("bills/<str:no>/return/", v.BillReturn.as_view()),

    # footfall, rules, alerts, audit, events
    path("foot/", v.FootAdd.as_view()),
    path("settings/", v.SettingsView.as_view()),
    path("alerts/dismiss/", v.AlertDismiss.as_view()),
    path("audit/", v.AuditView.as_view()),
    path("events/", v.EventAdd.as_view()),

    # team
    path("team/members/", v.MemberAdd.as_view()),
    path("team/members/<int:mid>/", v.MemberDetail.as_view()),
    path("team/regenerate-code/", v.CodeRegenerate.as_view()),

    # whole-shop data (admin)
    path("data/demo/", v.DemoLoad.as_view()),
    path("data/clear/", v.DataClear.as_view()),
    path("data/import-legacy/", v.LegacyImport.as_view()),

    # reports, prediction, PDF / Excel
    path("stock-flow/", v.StockFlowView.as_view()),
    path("predictions/", v.PredictionView.as_view()),
    path("reports/<str:kind>/", v.ReportView.as_view()),
]
