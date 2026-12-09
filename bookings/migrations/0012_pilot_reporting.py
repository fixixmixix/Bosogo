from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("bookings", "0011_telegram_delivery_log")]

    operations = [
        migrations.AlterField(
            model_name="booking",
            name="source",
            field=models.CharField(
                blank=True, default="", max_length=12,
                choices=[
                    ("", "Не указан"), ("storefront", "Витрина"), ("phone", "Телефон"),
                    ("whatsapp", "WhatsApp"), ("instagram", "Instagram"), ("partner", "Партнёр"),
                    ("other", "Другой источник"),
                ],
            ),
        ),
        migrations.AlterField(
            model_name="productevent",
            name="name",
            field=models.CharField(max_length=20, choices=[
                ("hold_created", "Резервы с витрины"), ("booking_confirmed", "Подтверждённые брони"),
                ("checkout_recorded", "Оформленные выезды"), ("cleaning_completed", "Завершённые уборки"),
                ("booking_cancelled", "Отмены"),
            ]),
        ),
    ]
