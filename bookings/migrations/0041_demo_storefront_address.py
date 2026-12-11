from django.db import migrations


def rename_demo_storefront(apps, schema_editor):
    Cottage = apps.get_model("bookings", "Cottage")
    if Cottage.objects.filter(slug="issyk-kul").exists():
        return
    Cottage.objects.filter(slug="chon-kemin", is_demo=True).update(slug="issyk-kul")


def restore_demo_storefront(apps, schema_editor):
    Cottage = apps.get_model("bookings", "Cottage")
    if Cottage.objects.filter(slug="chon-kemin").exists():
        return
    Cottage.objects.filter(slug="issyk-kul", is_demo=True).update(slug="chon-kemin")


class Migration(migrations.Migration):
    dependencies = [("bookings", "0040_cottage_contact_phone")]

    operations = [migrations.RunPython(rename_demo_storefront, restore_demo_storefront)]
