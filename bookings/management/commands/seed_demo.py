from django.core.management.base import BaseCommand
from django.db import transaction

from bookings.models import Cottage, Organization


class Command(BaseCommand):
    help = "Create the local demonstration cottage."

    @transaction.atomic
    def handle(self, *args, **options):
        organization, _ = Organization.objects.get_or_create(
            slug="bosogo-demo", defaults={"name": "BosoGo Demo"}
        )
        cottage, created = Cottage.objects.get_or_create(
            slug="chon-kemin",
            defaults={
                "organization": organization,
                "name": "Домик в Чон-Кемине",
                "location": "Чон-Кемин, Чуйская область",
                "description": "Выберите даты поездки и оставьте заявку на весь домик.",
                "weekday_price": 6500,
                "weekend_price": 8500,
                "is_published": True,
                "is_demo": True,
            },
        )
        self.stdout.write(f"{'Created' if created else 'Found'} demo cottage: {cottage.slug}")
