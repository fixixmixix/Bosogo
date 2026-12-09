from datetime import timedelta

from django.db.models import Count, F, Q, Sum
from django.utils import timezone

from .models import Booking, BookingPayment, CleaningTask, LateTransfer, ProductEvent


PILOT_PERIOD = timedelta(days=30)
CLEANING_DELAY = timedelta(hours=24)


def pilot_report(bookings):
    now = timezone.now()
    period = (now - PILOT_PERIOD, now)
    events = ProductEvent.objects.filter(booking__in=bookings, occurred_at__range=period)
    counts = dict(events.values_list("name").annotate(total=Count("pk")))
    source_counts = (
        events.filter(name__in=(
            ProductEvent.Name.HOLD_CREATED,
            ProductEvent.Name.BOOKING_CONFIRMED,
            ProductEvent.Name.BOOKING_CANCELLED,
        )).values("booking__source").annotate(
            holds=Count("pk", filter=Q(name=ProductEvent.Name.HOLD_CREATED)),
            confirmed=Count("pk", filter=Q(name=ProductEvent.Name.BOOKING_CONFIRMED)),
            cancelled=Count("pk", filter=Q(name=ProductEvent.Name.BOOKING_CANCELLED)),
        )
    )
    source_totals = {row["booking__source"]: row for row in source_counts}
    sources = [
        (label, source_totals[source]["holds"], source_totals[source]["confirmed"],
         source_totals[source]["cancelled"])
        for source, label in Booking.Source.choices if source in source_totals
    ]

    prepayments = bookings.filter(
        prepaid_at__range=period, prepayment_amount__gt=0, applied_late_transfer__isnull=True,
    ).aggregate(count=Count("pk"), total=Sum("prepayment_amount", default=0))
    supplements = BookingPayment.objects.filter(
        booking__in=bookings, recorded_at__range=period,
    ).aggregate(count=Count("pk"), total=Sum("amount", default=0))
    late_transfers = LateTransfer.objects.filter(
        booking__in=bookings, recorded_at__range=period,
    ).aggregate(count=Count("pk"), total=Sum("amount", default=0))
    receipts = {
        field: prepayments[field] + supplements[field] + late_transfers[field] for field in ("count", "total")
    }

    cleaning = CleaningTask.objects.filter(
        booking__in=bookings, created_at__range=period,
    ).aggregate(
        overdue=Count("pk", filter=Q(done_at__isnull=True, created_at__lt=now - CLEANING_DELAY)),
        completed_late=Count("pk", filter=Q(done_at__gt=F("created_at") + CLEANING_DELAY)),
    )
    return {
        "metrics": [(label, counts.get(name, 0)) for name, label in ProductEvent.Name.choices],
        "sources": sources,
        "receipts": receipts,
        "cleaning_delay": cleaning,
    }
