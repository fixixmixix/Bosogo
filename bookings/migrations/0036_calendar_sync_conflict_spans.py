from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("bookings", "0035_telegram_delivery_heartbeat"),
    ]

    operations = [
        migrations.AddField(
            model_name="cottagecalendarsource",
            name="conflict_spans",
            field=models.JSONField(blank=True, default=list, db_default=models.Value([], output_field=models.JSONField())),
        ),
    ]
