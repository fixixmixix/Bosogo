from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("bookings", "0036_calendar_sync_conflict_spans"),
    ]

    operations = [
        migrations.AddField(
            model_name=model_name,
            name="requested_prepayment_amount",
            field=models.PositiveBigIntegerField(blank=True, null=True),
        )
        for model_name in ("cottage", "booking")
    ]
