from django.core.management.base import BaseCommand
from django.utils import timezone

from bookings.models import Evidence
from bookings.readiness import PHOTO_RETENTION


class Command(BaseCommand):
    help = "Delete expired private photo content and keep the evidence history."

    def handle(self, *args, **options):
        cutoff = timezone.now() - PHOTO_RETENTION
        photos = Evidence.objects.filter(photo__isnull=False, created_at__lte=cutoff)
        count = photos.update(photo=None)
        self.stdout.write(f"Expired photos purged: {count}")
