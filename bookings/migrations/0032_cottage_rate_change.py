import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("bookings", "0031_cottage_calendar_source"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="CottageRateChange",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("previous_weekday_price", models.PositiveIntegerField()),
                ("previous_weekend_price", models.PositiveIntegerField()),
                ("weekday_price", models.PositiveIntegerField()),
                ("weekend_price", models.PositiveIntegerField()),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("actor", models.ForeignKey(
                    null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL,
                )),
                ("cottage", models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE, related_name="rate_changes", to="bookings.cottage",
                )),
            ],
        ),
    ]
