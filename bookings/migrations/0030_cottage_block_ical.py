from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("bookings", "0029_cottage_calendar_feed_key")]

    operations = [
        migrations.AddField(
            model_name="cottageblock",
            name="imported_from_ical",
            field=models.BooleanField(default=False),
        ),
    ]
