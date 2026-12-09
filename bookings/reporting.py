from collections import defaultdict
from datetime import datetime, time, timedelta

from django.db.models import Avg, BigIntegerField, Count, Exists, F, OuterRef, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import (
    Booking, BookingDepositMovement, BookingPayment, CleaningTask, CottageBlock, Evidence, Incident,
    IncidentImpact, IncidentRecovery, LateTransfer, ProductEvent, Promise,
)
from .readiness import CHECK_POLICIES


PILOT_PERIOD = timedelta(days=30)
CLEANING_DELAY = timedelta(hours=24)


CONFIRMED_STATUSES = (Booking.Status.CONFIRMED, Booking.Status.COMPLETED)


def covered_nights(intervals):
    covered = 0
    last_end = None
    for start, end in sorted(intervals):
        effective_start = max(last_end, start) if last_end else start
        if effective_start < end:
            covered += (end - effective_start).days
            last_end = end
    return covered


def occupancy_report(cottages, bookings, start, end):
    booked_intervals = defaultdict(list)
    closed_intervals = defaultdict(list)
    date_filter = {"check_in__lt": end, "check_out__gt": start}

    for cottage_id, check_in, check_out in bookings.filter(
        status__in=CONFIRMED_STATUSES, **date_filter,
    ).values_list("cottage_id", "check_in", "check_out").iterator():
        booked_intervals[cottage_id].append((max(check_in, start), min(check_out, end)))

    for cottage_id, check_in, check_out, reopened_at in CottageBlock.objects.filter(
        cottage__in=cottages, **date_filter,
    ).values_list("cottage_id", "check_in", "check_out", "reopened_at").iterator():
        effective_end = min(check_out, end)
        if reopened_at is not None:
            effective_end = min(effective_end, timezone.localdate(reopened_at))
        closed_intervals[cottage_id].append((max(check_in, start), effective_end))

    closed_by_cottage = {
        cottage_id: covered_nights(intervals) for cottage_id, intervals in closed_intervals.items()
    }
    closed = sum(closed_by_cottage.values())
    available = cottages.count() * (end - start).days - closed
    booked = sum(
        covered_nights(intervals + closed_intervals[cottage_id]) - closed_by_cottage.get(cottage_id, 0)
        for cottage_id, intervals in booked_intervals.items()
    )
    return {
        "start": start,
        "last_night": end - timedelta(days=1) if start < end else None,
        "available": available,
        "booked": booked,
        "closed": closed,
        "rate": round(100 * booked / available, 1) if available else None,
    }


def reliability_report(cottages, period):
    bookings = Booking.objects.filter(cottage__in=cottages)
    evidence = Evidence.objects.filter(
        promise_id=OuterRef("pk"),
        promise_version=OuterRef("version"),
        verification_policy=OuterRef("verification_policy"),
        created_at__lte=OuterRef("due_at"),
        valid_until__gt=OuterRef("due_at"),
    )
    counts = {
        row["kind"]: (row["due"], row["checked"])
        for row in Promise.objects.filter(
            booking__in=bookings.filter(status__in=CONFIRMED_STATUSES), due_at__range=period,
            required=True, verification_policy__in=CHECK_POLICIES,
        ).exclude(state=Promise.State.WAIVED).alias(on_time=Exists(evidence)).values("kind").annotate(
            due=Count("pk"), checked=Count("pk", filter=Q(on_time=True)),
        )
    }
    checks = [
        (label, due, checked, round(100 * checked / due, 1))
        for kind, label in Promise.Kind.choices if kind in counts
        for due, checked in (counts[kind],)
    ]
    total_due = sum(row[1] for row in checks)
    total_checked = sum(row[2] for row in checks)

    impacts = IncidentImpact.objects.filter(reservation__booking__in=bookings)
    closed = Q(resolved_at__range=period)
    incidents = Incident.objects.filter(
        Q(resource__cottage__in=cottages) | Q(pk__in=impacts.values("incident_id")),
    ).filter(Q(reported_at__range=period) | closed).aggregate(
        reported=Count("pk", filter=Q(reported_at__range=period)),
        resolved=Count("pk", filter=closed),
        mean_resolution=Avg(F("resolved_at") - F("reported_at"), filter=closed),
    )
    affected = impacts.filter(incident__reported_at__range=period).values("reservation__booking_id").distinct().count()
    replacements = IncidentRecovery.objects.filter(original__booking__in=bookings, applied_at__range=period).count()
    mean = incidents["mean_resolution"]
    return {
        "checks": checks,
        "check_totals": (
            "Всего", total_due, total_checked, round(100 * total_checked / total_due, 1) if total_due else None,
        ),
        "incident_metrics": [
            ("Зарегистрировано инцидентов", incidents["reported"]),
            ("Устранено инцидентов", incidents["resolved"]),
            ("Среднее время устранения, мин", round(mean.total_seconds() / 60, 1) if mean is not None else None),
            ("Брони и резервы, затронутые новыми инцидентами", affected),
            ("Применено замен услуг", replacements),
        ],
    }


def pilot_report(cottages, *, date_from=None, date_to=None, reliability_cottages=None):
    bookings = Booking.objects.filter(cottage__in=cottages)
    now = timezone.now()
    today = timezone.localdate(now)
    if date_from is None:
        period = (now - PILOT_PERIOD, now)
        night_start, night_end = today - PILOT_PERIOD, today
    else:
        period = (
            timezone.make_aware(datetime.combine(date_from, time.min)),
            min(now, timezone.make_aware(datetime.combine(date_to, time.max))),
        )
        night_start, night_end = date_from, min(today, date_to + timedelta(days=1))
    arrivals = bookings.filter(
        status__in=CONFIRMED_STATUSES, check_in__range=(night_start, date_to or today),
    )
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
    transfers = LateTransfer.objects.filter(booking__in=bookings)
    late_transfers = transfers.filter(recorded_at__range=period).aggregate(
        count=Count("pk"), total=Sum("amount", default=0),
    )
    refunded = transfers.filter(resolved_at__range=period, replacement__isnull=True).aggregate(
        total=Sum("amount", default=0),
    )["total"]
    due_before_supplements = arrivals.aggregate(
        total=Sum(F("total_price") - Coalesce("prepayment_amount", 0, output_field=BigIntegerField()), default=0),
    )["total"]
    paid_supplements = BookingPayment.objects.filter(booking__in=arrivals).aggregate(
        total=Sum("amount", default=0),
    )["total"]
    receipts = {
        field: prepayments[field] + supplements[field] + late_transfers[field] for field in ("count", "total")
    }

    movements = BookingDepositMovement.objects.filter(booking__in=bookings)
    period_deposits = dict(movements.filter(recorded_at__range=period).values_list("kind").annotate(
        total=Sum("amount"),
    ))
    deposit_balance = movements.filter(recorded_at__lte=period[1]).aggregate(
        total=Sum(BookingDepositMovement.balance_delta(), default=0),
    )["total"]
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
        "occupancy": occupancy_report(cottages, bookings, night_start, night_end),
        "deposits": [
            ("Получено", period_deposits.get(BookingDepositMovement.Kind.RECEIVED, 0)),
            ("Возвращено", period_deposits.get(BookingDepositMovement.Kind.REFUNDED, 0)),
            ("Удержано", period_deposits.get(BookingDepositMovement.Kind.RETAINED, 0)),
            ("Остаток залогов на конец периода", deposit_balance),
        ],
        "cash_totals": [
            ("Записанные возвраты", refunded),
            ("Поступления за вычетом записанных возвратов", receipts["total"] - refunded),
            ("Текущий остаток по заездам периода", due_before_supplements - paid_supplements),
        ],
        "period": tuple(timezone.localtime(value).date() for value in period),
        "reliability": (
            reliability_report(reliability_cottages, period) if reliability_cottages is not None else None
        ),
    }
