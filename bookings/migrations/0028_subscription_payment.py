import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("bookings", "0027_organization_subscription"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="organizationsubscription",
            name="paid_from",
            field=models.DateField(blank=True, null=True, verbose_name="Активный период с"),
        ),
        migrations.AddConstraint(
            model_name="organizationsubscription",
            constraint=models.CheckConstraint(
                condition=models.Q(paid_from__isnull=True)
                | models.Q(paid_through__isnull=False, paid_through__gte=models.F("paid_from")),
                name="subscription_paid_dates_order",
            ),
        ),
        migrations.CreateModel(
            name="SubscriptionPayment",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("reference", models.CharField(max_length=100, verbose_name="Номер операции")),
                ("amount", models.PositiveBigIntegerField(verbose_name="Получено, сом")),
                ("period_start", models.DateField(verbose_name="Период с")),
                ("period_end", models.DateField(verbose_name="Период по")),
                ("confirmed_at", models.DateTimeField(default=django.utils.timezone.now, verbose_name="Подтверждено")),
                ("confirmed_by", models.ForeignKey(
                    null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL,
                )),
                ("subscription", models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT, related_name="payments",
                    to="bookings.organizationsubscription",
                )),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=("subscription", "reference"), name="unique_subscription_payment_ref"),
                    models.CheckConstraint(condition=models.Q(amount__gt=0), name="subscription_payment_positive"),
                    models.CheckConstraint(
                        condition=models.Q(period_end__gte=models.F("period_start")),
                        name="subscription_payment_dates_order",
                    ),
                ],
            },
        ),
    ]
