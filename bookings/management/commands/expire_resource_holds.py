from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from bookings.models import Booking, ResourceReservation


class Command(BaseCommand):
    help = "Mark expired resource holds in batches without changing booking history."

    @transaction.atomic
    def handle(self, *args, **options):
        now = timezone.now()
        stale = ResourceReservation.objects.filter(
            status=ResourceReservation.Status.HELD, hold_expires_at__lte=now,
        )
        booking_ids = list(
            Booking.objects.filter(status=Booking.Status.HOLD, hold_expires_at__lte=now)
            .filter(Exists(stale.filter(booking_id=OuterRef("pk"))))
            .order_by("pk").select_for_update(skip_locked=True)
            .values_list("pk", flat=True)[:1000]
        )
        count = stale.filter(booking_id__in=booking_ids).update(status=ResourceReservation.Status.EXPIRED)
        self.stdout.write(f"Expired resource slots: {count}")
