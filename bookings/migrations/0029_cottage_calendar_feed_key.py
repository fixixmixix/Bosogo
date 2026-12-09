from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("bookings", "0028_subscription_payment")]

    operations = [
        migrations.AddField(
            model_name="cottage",
            name="calendar_feed_key",
            field=models.UUIDField(editable=False, null=True, unique=True),
        ),
    ]
