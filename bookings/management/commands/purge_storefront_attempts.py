from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from bookings.models import StorefrontAttempt


class Command(BaseCommand):
    help = "Delete pseudonymous storefront request counters older than 24 hours."

    def handle(self, *args, **options):
        count, _ = StorefrontAttempt.objects.filter(
            window_start__lt=timezone.now() - timedelta(hours=24),
        ).delete()
        self.stdout.write(f"Expired storefront counters purged: {count}")
