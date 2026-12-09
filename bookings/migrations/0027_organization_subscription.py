import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("bookings", "0026_weather_signal")]

    operations = [
        migrations.CreateModel(
            name="OrganizationSubscription",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("plan_name", models.CharField(max_length=80, verbose_name="Тариф")),
                ("monthly_price_per_cottage", models.PositiveBigIntegerField(
                    blank=True, null=True, verbose_name="Сом за объект в месяц",
                )),
                ("trial_ends_on", models.DateField(blank=True, null=True, verbose_name="Пробный период по")),
                ("paid_through", models.DateField(blank=True, null=True, verbose_name="Активный период по")),
                ("grace_days", models.PositiveSmallIntegerField(default=0, verbose_name="Дней льготного периода")),
                ("pause_public_on_expiry", models.BooleanField(
                    default=False, verbose_name="Приостанавливать заявки после истечения срока",
                )),
                ("organization", models.OneToOneField(
                    on_delete=django.db.models.deletion.CASCADE, related_name="subscription", to="bookings.organization",
                )),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(trial_ends_on__isnull=False) | models.Q(paid_through__isnull=False),
                        name="subscription_has_end_date",
                    ),
                ],
            },
        ),
    ]
