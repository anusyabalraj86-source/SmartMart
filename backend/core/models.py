"""
SmartMart database models.

Everything that belongs to a store hangs off a Shop. Users join a shop through Membership
(role = admin / manager / staff). Every query in the API is filtered by the caller's shop,
so users of the same shop see the same data and users of other shops see none of it.
"""
import secrets

from django.conf import settings
from django.db import models
from django.db.models import Q

CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"      # no 0/O/1/I so codes are easy to read out loud
ROLE_ADMIN, ROLE_MANAGER, ROLE_STAFF = "admin", "manager", "staff"
ROLE_RANK = {ROLE_STAFF: 1, ROLE_MANAGER: 2, ROLE_ADMIN: 3}


def make_code(n=8):
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(n))


def new_shop_code():
    while True:
        code = make_code()
        if not Shop.objects.filter(code=code).exists():
            return code


def default_cfg():
    return {"exp": 15, "nosale": 14, "queue": 8, "gst": 5}


class Shop(models.Model):
    name = models.CharField(max_length=120)
    code = models.CharField(max_length=12, unique=True, default=new_shop_code)   # the "shop code" others use to join
    created_at = models.DateTimeField(auto_now_add=True)
    unclaimed = models.BooleanField(default=False)       # data carried over from the old single-store database; first admin to register adopts it
    cfg = models.JSONField(default=default_cfg)          # alert rules + GST % (exp, nosale, queue, gst)
    queue = models.PositiveIntegerField(default=0)       # customers waiting at billing
    bill_seq = models.PositiveBigIntegerField(default=0)  # counter used to number new bills
    # Revision counters. Every change bumps the matching counters; browsers poll them to know what to re-download.
    rev_products = models.PositiveIntegerField(default=1)
    rev_bills = models.PositiveIntegerField(default=1)
    rev_foot = models.PositiveIntegerField(default=1)
    rev_misc = models.PositiveIntegerField(default=1)
    rev_team = models.PositiveIntegerField(default=1)

    def __str__(self):
        return f"{self.name} ({self.code})"


class Membership(models.Model):
    ROLES = [(ROLE_ADMIN, "Admin"), (ROLE_MANAGER, "Manager"), (ROLE_STAFF, "Staff")]
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="membership")
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="members")
    role = models.CharField(max_length=10, choices=ROLES, default=ROLE_STAFF)
    joined_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.user} - {self.role} @ {self.shop.name}"


class Product(models.Model):
    """A product of one shop (client_id = the public product id used by the front-end)."""
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="products")
    client_id = models.CharField(max_length=40)
    name = models.CharField(max_length=200)
    barcode = models.CharField(max_length=64, blank=True)
    category = models.CharField(max_length=100, blank=True)
    price = models.DecimalField(max_digits=12, decimal_places=2, default=0)          # selling price
    cost = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)  # purchase price (None = not entered)
    reorder_level = models.IntegerField(default=0)
    stock = models.IntegerField(default=0)       # sum of all batches
    batches = models.JSONField(default=list)     # [{qty, mfg, exp}]
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        unique_together = ("shop", "client_id")
        indexes = [models.Index(fields=["shop", "barcode"])]

    def __str__(self):
        return self.name


class InventorySnapshot(models.Model):
    """Stock level of a product on a given (local) day. Updated on every stock change, so the last value of the day wins."""
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="snapshots")
    date = models.DateField()
    stock = models.IntegerField()

    class Meta:
        unique_together = ("product", "date")
        indexes = [models.Index(fields=["date"])]


class Bill(models.Model):
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="bills")
    bill_no = models.CharField(max_length=64)
    time = models.DateTimeField(db_index=True)
    source = models.CharField(max_length=60, blank=True)
    subtotal = models.DecimalField(max_digits=14, decimal_places=2, default=0)   # before discount and GST
    discount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    gst = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=14, decimal_places=2, default=0)      # what the customer paid
    customer = models.CharField(max_length=120, blank=True)
    phone = models.CharField(max_length=30, blank=True)
    pay_method = models.CharField(max_length=12, blank=True)                     # Cash | UPI | Card
    received = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    created_by = models.CharField(max_length=254, blank=True)                    # e-mail of the user who made the bill
    missed = models.IntegerField(default=0)                                      # imported lines whose barcode was unknown
    client_ref = models.CharField(max_length=64, blank=True)                     # lets a retried request return the same bill instead of making a second one

    class Meta:
        ordering = ["time"]
        unique_together = ("shop", "bill_no")
        constraints = [models.UniqueConstraint(fields=["shop", "client_ref"], condition=~Q(client_ref=""), name="uniq_bill_client_ref")]


class BillItem(models.Model):
    bill = models.ForeignKey(Bill, on_delete=models.CASCADE, related_name="items")
    product_id = models.CharField(max_length=40, db_index=True)   # the product's public id (kept even if the product is deleted)
    name = models.CharField(max_length=200)
    qty = models.IntegerField()
    price = models.DecimalField(max_digits=12, decimal_places=2)
    cost = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)  # purchase price at time of sale


class FootEntry(models.Model):
    """Footfall counted by the webcam counter or logged manually."""
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="foot")
    time = models.DateTimeField(db_index=True)
    direction = models.CharField(max_length=3)    # in | out
    gender = models.CharField(max_length=10, blank=True)

    class Meta:
        indexes = [models.Index(fields=["shop", "time"])]


class StockReceipt(models.Model):
    """Stock received (restocked) on the Products page."""
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="receipts")
    product_id = models.CharField(max_length=40, db_index=True)
    name = models.CharField(max_length=200)
    qty = models.IntegerField()
    time = models.DateTimeField(db_index=True)
    mfg = models.CharField(max_length=20, blank=True)
    exp = models.CharField(max_length=20, blank=True)
    by = models.CharField(max_length=254, blank=True)


class WriteOff(models.Model):
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="writeoffs")
    product_id = models.CharField(max_length=40, db_index=True)
    name = models.CharField(max_length=200)
    qty = models.IntegerField()
    time = models.DateTimeField(db_index=True)
    reason = models.CharField(max_length=20, blank=True)
    by = models.CharField(max_length=254, blank=True)


class ReturnRecord(models.Model):
    """A bill that was cancelled on the Bills page (its items went back into stock)."""
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="returns")
    bill_no = models.CharField(max_length=64)
    time = models.DateTimeField()
    total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    by = models.CharField(max_length=254, blank=True)
    items = models.JSONField(default=list)


class AlertDismissal(models.Model):
    """'Mark as restocked / replaced / dismiss' on the Alerts page. Shared by the whole shop."""
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="dismissals")
    key = models.CharField(max_length=200)

    class Meta:
        unique_together = ("shop", "key")


class AuditCount(models.Model):
    """Counted shelf quantity entered in Reports > Stock audit."""
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="audit_counts")
    product_id = models.CharField(max_length=40)
    counted = models.IntegerField()

    class Meta:
        unique_together = ("shop", "product_id")


class FestivalEvent(models.Model):
    """Festivals and offers on the Footfall page."""
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="events")
    name = models.CharField(max_length=120)
    start = models.DateField()
    end = models.DateField()


class ActivityLog(models.Model):
    """Who changed what (shown to managers on the Team page)."""
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="activity")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    email = models.CharField(max_length=254, blank=True)
    action = models.CharField(max_length=40)
    detail = models.CharField(max_length=300, blank=True)
    time = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-time", "-id"]
