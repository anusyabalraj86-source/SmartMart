from django.contrib import admin

from .models import (ActivityLog, Bill, FestivalEvent, FootEntry, Membership, Product, ReturnRecord, Shop,
                     StockReceipt, WriteOff)


@admin.register(Shop)
class ShopAdmin(admin.ModelAdmin):
    list_display = ("name", "code", "created_at", "unclaimed")
    search_fields = ("name", "code")


@admin.register(Membership)
class MembershipAdmin(admin.ModelAdmin):
    list_display = ("user", "shop", "role", "joined_at")
    list_filter = ("role", "shop")


for m in (Product, Bill, FootEntry, StockReceipt, WriteOff, ReturnRecord, FestivalEvent, ActivityLog):
    admin.site.register(m)
