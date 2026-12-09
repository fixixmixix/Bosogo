from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("bookings", "0015_merge_promise_engine")]

    operations = [
        migrations.AddField(
            model_name="cleaningtask",
            name="started_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddConstraint(
            model_name="cleaningtask",
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(done_at__isnull=True) | models.Q(started_at__isnull=True)
                    | models.Q(done_at__gte=models.F("started_at"))
                ),
                name="cleaning_task_completion_after_start",
            ),
        ),
    ]
