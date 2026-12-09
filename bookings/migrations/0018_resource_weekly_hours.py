from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("bookings", "0017_promise_evidence")]

    operations = [
        migrations.AddField(
            model_name="resource",
            name="weekly_hours",
            field=models.JSONField(blank=True, default=None, null=True),
        ),
    ]
