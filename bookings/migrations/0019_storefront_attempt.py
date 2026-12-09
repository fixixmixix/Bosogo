from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("bookings", "0018_resource_weekly_hours")]

    operations = [
        migrations.CreateModel(
            name="StorefrontAttempt",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("window_start", models.DateTimeField()),
                ("network_key", models.CharField(max_length=64)),
                ("attempts", models.PositiveIntegerField()),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("window_start", "network_key"), name="unique_storefront_attempt_window",
                    ),
                ],
            },
        ),
    ]
