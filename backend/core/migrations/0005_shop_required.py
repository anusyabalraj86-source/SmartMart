import django.db.models.deletion
from django.db import migrations, models


def shop_fk(related):
    return models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name=related, to="core.shop")


class Migration(migrations.Migration):
    dependencies = [("core", "0004_move_old_data_into_shop")]
    operations = [
        migrations.AlterField(model_name="product", name="shop", field=shop_fk("products")),
        migrations.AlterField(model_name="bill", name="shop", field=shop_fk("bills")),
        migrations.AlterField(model_name="footentry", name="shop", field=shop_fk("foot")),
        migrations.AlterField(model_name="stockreceipt", name="shop", field=shop_fk("receipts")),
        migrations.AlterField(model_name="writeoff", name="shop", field=shop_fk("writeoffs")),
    ]
