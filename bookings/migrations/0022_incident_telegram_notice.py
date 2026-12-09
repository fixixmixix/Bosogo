import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("bookings", "0021_resource_incidents")]

    operations = [
        migrations.AlterField(
            model_name="telegramnotice",
            name="booking",
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, to="bookings.booking"),
        ),
        migrations.AddField(
            model_name="telegramnotice",
            name="incident",
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, to="bookings.incident"),
        ),
        migrations.AlterField(
            model_name="telegramnotice",
            name="kind",
            field=models.CharField(max_length=10, choices=[
                ("hold", "Новая заявка"), ("cleaning", "Новая уборка"), ("incident", "Сбой ресурса"),
            ]),
        ),
        migrations.AddConstraint(
            model_name="telegramnotice",
            constraint=models.UniqueConstraint(fields=("incident", "recipient"), name="unique_incident_notice_recipient"),
        ),
        migrations.AddConstraint(
            model_name="telegramnotice",
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(kind="incident", booking__isnull=True, incident__isnull=False)
                    | models.Q(kind__in=("hold", "cleaning"), booking__isnull=False, incident__isnull=True)
                ),
                name="telegram_notice_matches_subject",
            ),
        ),
    ]
