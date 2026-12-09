from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("bookings", "0008_latetransfer")]

    operations = [
        migrations.AlterField(
            model_name="membership",
            name="role",
            field=models.CharField(
                choices=[("owner", "Владелец"), ("manager", "Менеджер"), ("cleaner", "Смотритель")],
                max_length=10,
            ),
        ),
    ]
