import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("bookings", "0009_membership_manager")]

    operations = [
        migrations.CreateModel(
            name="CleaningIncident",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("submission_key", models.UUIDField(editable=False, unique=True)),
                ("comment", models.CharField(max_length=500)),
                ("photo", models.BinaryField()),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("cleaner", models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, to="bookings.membership")),
                ("task", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="incidents", to="bookings.cleaningtask")),
            ],
        ),
    ]
