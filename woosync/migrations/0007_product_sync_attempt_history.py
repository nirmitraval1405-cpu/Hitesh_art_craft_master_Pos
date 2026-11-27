from django.db import migrations, models
import django.db.models.deletion
import django.utils.timezone


class Migration(migrations.Migration):

    dependencies = [
        ("woosync", "0006_map_woo_variations_to_pos_products"),
    ]

    operations = [
        migrations.CreateModel(
            name="ProductSyncAttempt",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("attempt_number", models.PositiveIntegerField()),
                ("attempted_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("succeeded", models.BooleanField(default=False)),
                ("product_name", models.CharField(blank=True, max_length=200)),
                ("sku", models.CharField(blank=True, max_length=100)),
                ("woo_product_id", models.PositiveBigIntegerField(blank=True, null=True)),
                ("woo_variation_id", models.PositiveBigIntegerField(blank=True, null=True)),
                ("endpoint", models.CharField(blank=True, max_length=255)),
                ("http_status", models.PositiveSmallIntegerField(blank=True, null=True)),
                (
                    "requested_stock_quantity",
                    models.DecimalField(blank=True, decimal_places=3, max_digits=12, null=True),
                ),
                ("response_body", models.TextField(blank=True)),
                ("error", models.TextField(blank=True)),
                (
                    "job",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="sync_attempts",
                        to="woosync.productsyncjob",
                    ),
                ),
            ],
            options={
                "ordering": ["-attempted_at", "-id"],
            },
        ),
    ]
