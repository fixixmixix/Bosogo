import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("bookings", "0022_incident_telegram_notice"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="IncidentRecovery",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("consent_note", models.CharField(max_length=300)),
                ("applied_at", models.DateTimeField(auto_now_add=True)),
                ("incident", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="recoveries", to="bookings.incident")),
                ("original", models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, related_name="recovery_from", to="bookings.resourcereservation")),
                ("replacement", models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, related_name="recovery_to", to="bookings.resourcereservation")),
                ("applied_by", models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL)),
            ],
        ),
    ]
