import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("bookings", "0019_storefront_attempt")]

    operations = [
        migrations.AddField(
            model_name="resource",
            name="staff_member",
            field=models.OneToOneField(
                blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                related_name="staff_resource", to="bookings.membership",
            ),
        ),
        migrations.AddConstraint(
            model_name="resource",
            constraint=models.CheckConstraint(
                condition=models.Q(staff_member__isnull=True) | models.Q(kind="staff"), name="resource_staff_link_kind",
            ),
        ),
    ]
