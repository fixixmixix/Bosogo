import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("bookings", "0016_cleaning_task_start"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="Evidence",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("promise_version", models.PositiveIntegerField()),
                ("verification_policy", models.CharField(max_length=12, choices=[
                    ("staff_check", "Проверка сотрудником"), ("photo", "Фото"), ("device", "Устройство"),
                    ("manual", "Ручная проверка"), ("none", "Проверка не предусмотрена"),
                ])),
                ("request_key", models.UUIDField(editable=False)),
                ("kind", models.CharField(max_length=8, choices=[("checkbox", "Чек-лист"), ("photo", "Фото JPEG")])),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("valid_until", models.DateTimeField()),
                ("description", models.CharField(blank=True, max_length=500)),
                ("photo", models.BinaryField(null=True)),
                ("promise", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                                             related_name="evidence", to="bookings.promise")),
                ("task", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                          to="bookings.cleaningtask")),
                ("created_by", models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL,
                                                to=settings.AUTH_USER_MODEL)),
            ],
            options={
                "indexes": [models.Index(fields=["promise", "-created_at", "-id"], name="promise_evidence_latest")],
                "constraints": [
                    models.UniqueConstraint(fields=("promise", "request_key"), name="promise_evidence_request"),
                    models.CheckConstraint(condition=models.Q(valid_until__gt=models.F("created_at")),
                                           name="evidence_validity_order"),
                    models.CheckConstraint(condition=models.Q(photo__isnull=True) | models.Q(kind="photo"),
                                           name="evidence_photo_kind"),
                ],
            },
        ),
    ]
