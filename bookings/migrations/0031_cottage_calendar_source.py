import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("bookings", "0030_cottage_block_ical"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="CottageCalendarSource",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("url", models.URLField(max_length=2048)),
                ("state", models.CharField(max_length=12, choices=[
                    ("synced", "Обновлено"), ("conflict", "Конфликт с бронями или резервами"),
                    ("unavailable", "Источник недоступен"), ("invalid", "Файл календаря не поддерживается"),
                    ("revoked", "Доступ подключившего владельца отозван"),
                ])),
                ("next_sync_at", models.DateTimeField(db_index=True, null=True)),
                ("last_attempt_at", models.DateTimeField(null=True)),
                ("last_success_at", models.DateTimeField(null=True)),
                ("configured_by", models.ForeignKey(
                    null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL,
                )),
                ("cottage", models.OneToOneField(
                    on_delete=django.db.models.deletion.CASCADE, related_name="calendar_source", to="bookings.cottage",
                )),
            ],
        ),
    ]
