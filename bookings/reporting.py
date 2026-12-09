from collections import defaultdict
from datetime import timedelta

from django.db.models import Count, F, Q, Sum
from django.utils import timezone

from .models import Booking, BookingPayment, CleaningTask, CottageBlock, LateTransfer, ProductEvent


PILOT_PERIOD = timedelta(days=30)
CLEANING_DELAY = timedelta(hours=24)


def occupancy_report(cottages, bookings, today):
    start = today - PILOT_PERIOD
    booked_nights = defaultdict(set)
    closed_nights = defaultdict(set)
    date_filter = {"check_in__lt": today, "check_out__gt": start}

    for cottage_id, check_in, check_out in bookings.filter(
        status__in=(Booking.Status.CONFIRMED, Booking.Status.COMPLETED), **date_filter,
    ).values_list("cottage_id", "check_in", "check_out").iterator():
        booked_nights[cottage_id].update(range((max(check_in, start) - start).days,
                                              (min(check_out, today) - start).days))

    for cottage_id, check_in, check_out, reopened_at in CottageBlock.objects.filter(
        cottage__in=cottages, **date_filter,
    ).values_list("cottage_id", "check_in", "check_out", "reopened_at").iterator():
        end = min(check_out, today)
        if reopened_at is not None:
            end = min(end, timezone.localdate(reopened_at))
        closed_nights[cottage_id].update(range((max(check_in, start) - start).days, (end - start).days))

    closed = sum(len(nights) for nights in closed_nights.values())
    available = cottages.count() * PILOT_PERIOD.days - closed
    booked = sum(len(nights - closed_nights[cottage_id]) for cottage_id, nights in booked_nights.items())
    return {
        "start": start,
        "last_night": today - timedelta(days=1),
        "available": available,
        "booked": booked,
        "closed": closed,
        "rate": round(100 * booked / available, 1) if available else None,
    }


def pilot_report(cottages):
    bookings = Booking.objects.filter(cottage__in=cottages)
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
        "occupancy": occupancy_report(cottages, bookings, timezone.localdate(now)),
    }
