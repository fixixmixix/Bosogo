from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("bookings", "0009_backfill_cottage_resources"),
        ("bookings", "0014_booking_deposit_movements"),
    ]

    operations = []
