from django.contrib import admin
from django.urls import include, path

from core import views

urlpatterns = [
    path("", views.index, name="index"),          # serves the existing index.html
    path("admin/", admin.site.urls),
    path("api/", include("core.urls")),
]
