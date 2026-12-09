import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("bookings", "0013_booking_guest_anonymization"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="BookingDepositMovement",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("request_key", models.UUIDField(editable=False)),
                ("kind", models.CharField(max_length=10, choices=[
                    ("received", "Получение"), ("refunded", "Возврат"), ("retained", "Удержание"),
                ])),
                ("amount", models.PositiveBigIntegerField()),
                ("note", models.CharField(blank=True, max_length=250)),
                ("recorded_at", models.DateTimeField(auto_now_add=True)),
                ("booking", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                                              related_name="deposit_movements", to="bookings.booking")),
                ("recorded_by", models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL,
                                                  to=settings.AUTH_USER_MODEL)),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(condition=models.Q(amount__gt=0), name="deposit_movement_positive"),
                    models.CheckConstraint(condition=models.Q(kind__in=["received", "refunded", "retained"]),
                                           name="deposit_movement_kind"),
                    models.UniqueConstraint(fields=("booking", "request_key"), name="unique_deposit_movement_request"),
                ],
            },
        ),
    ]
