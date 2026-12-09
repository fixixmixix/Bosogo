from django.db import migrations, models
from django.utils import timezone


class Migration(migrations.Migration):
    dependencies = [("bookings", "0010_cleaningincident")]

    operations = [
        migrations.AlterField(
            model_name="telegramnotice", name="attempts", field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="telegramnotice", name="cycle_start_attempts", field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="telegramnotice", name="created_at", field=models.DateTimeField(null=True),
        ),
        migrations.AlterField(
            model_name="telegramnotice", name="created_at", field=models.DateTimeField(default=timezone.now, null=True),
        ),
        migrations.AddField(
            model_name="telegramnotice", name="last_attempt_at", field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="telegramnotice", name="last_error",
            field=models.CharField(blank=True, choices=[
                ("api", "Ошибка Telegram"),
                ("rate_limit", "Ограничение частоты Telegram"),
                ("lease_expired", "Попытка прервана"),
            ], max_length=20),
        ),
        migrations.AddField(
            model_name="telegramnotice", name="skipped_at", field=models.DateTimeField(null=True),
        ),
    ]
