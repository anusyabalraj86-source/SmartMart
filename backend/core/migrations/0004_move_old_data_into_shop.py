"""
Data step: if the old single-store database already holds products, bills or footfall,
put them into one shop so nothing is lost. The first admin who registers adopts that shop.
"""
import secrets

from django.db import migrations

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def forwards(apps, schema_editor):
    Shop = apps.get_model("core", "Shop")
    models = [apps.get_model("core", n) for n in ("Product", "Bill", "FootEntry", "StockReceipt", "WriteOff")]
    if not any(m.objects.filter(shop__isnull=True).exists() for m in models):
        return
    code = "".join(secrets.choice(ALPHABET) for _ in range(8))
    shop = Shop.objects.create(name="My Store", code=code, unclaimed=True)
    for m in models:
        m.objects.filter(shop__isnull=True).update(shop=shop)


class Migration(migrations.Migration):
    dependencies = [("core", "0003_multi_shop_nullable")]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
