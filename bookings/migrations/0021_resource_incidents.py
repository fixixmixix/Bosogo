import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("bookings", "0020_resource_staff_member"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="Incident",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("request_key", models.UUIDField(editable=False)),
                ("description", models.CharField(max_length=500)),
                ("reported_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("expected_end", models.DateTimeField(blank=True, null=True)),
                ("resolved_at", models.DateTimeField(blank=True, null=True)),
                ("resource", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                                               related_name="outages", to="bookings.resource")),
                ("reported_by", models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL,
                                                  related_name="+", to=settings.AUTH_USER_MODEL)),
                ("resolved_by", models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL,
                                                  related_name="+", to=settings.AUTH_USER_MODEL)),
            ],
            options={
                "indexes": [
                    models.Index(fields=["resource", "reported_at"], condition=models.Q(resolved_at__isnull=True),
                                 name="open_resource_incident"),
                ],
                "constraints": [
                    models.UniqueConstraint(fields=("resource", "request_key"), name="resource_incident_request"),
                    models.CheckConstraint(
                        condition=models.Q(expected_end__isnull=True) | models.Q(expected_end__gt=models.F("reported_at")),
                        name="incident_end_after_report",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="IncidentImpact",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("incident", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                               related_name="impacts", to="bookings.incident")),
                ("reservation", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                                                  to="bookings.resourcereservation")),
                ("promise", models.ForeignKey(null=True, on_delete=django.db.models.deletion.PROTECT,
                                              related_name="incident_impacts", to="bookings.promise")),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=("incident", "reservation", "promise"), nulls_distinct=False,
                                            name="unique_incident_impact"),
                ],
            },
        ),
    ]
