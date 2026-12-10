from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from heapq import nsmallest
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext

from .models import Booking, CleaningTask, Incident, Promise, Resource, ResourceReservation


LOCAL = ZoneInfo("Asia/Bishkek")
ALTERNATIVE_LIMIT = 3
ALTERNATIVE_HORIZON = timedelta(days=7)
ALTERNATIVE_SPACING = timedelta(hours=1)
MINUTE = timedelta(minutes=1)


@dataclass(frozen=True)
class Slot:
    resource: Resource
    start_at: datetime
    end_at: datetime


@dataclass(frozen=True)
class Feasibility:
    status: str
    reasons: tuple[tuple[str, str], ...]
    estimated_ready_at: datetime
    slack_minutes: int
    deadline: datetime
    alternatives: tuple[Slot, ...] = ()


def local_time(day, hour=0):
    return datetime.combine(day, time(hour), tzinfo=LOCAL)


def cottage_resource(cottage):
    return Resource.objects.get_or_create(
        cottage=cottage,
        defaults={
            "organization_id": cottage.organization_id, "kind": Resource.Kind.COTTAGE,
            "name": cottage.name,
        },
    )[0]


def active_slots(now):
    return ResourceReservation.objects.filter(
        Q(status=ResourceReservation.Status.CONFIRMED)
        | Q(status=ResourceReservation.Status.HELD, hold_expires_at__gt=now,
            booking__status=Booking.Status.HOLD, booking__hold_expires_at__gt=now)
    )


def overlap(slot, now, booking_id=None):
    conflicts = active_slots(now).filter(
        resource_id=slot.resource.pk, start_at__lt=slot.end_at, end_at__gt=slot.start_at,
    )
    if booking_id is not None:
        conflicts = conflicts.exclude(booking_id=booking_id)
    return conflicts.exists()


def overlapping_outages(start, end):
    return Incident.objects.filter(
        resolved_at__isnull=True, reported_at__lt=end,
    ).filter(Q(expected_end__isnull=True) | Q(expected_end__gt=start))


def resource_outages(resource_id, start, end):
    return overlapping_outages(start, end).filter(resource_id=resource_id)


def working_windows(hours, start, end):
    if hours is None:
        yield start, end
        return
    day = start.astimezone(LOCAL).date() - timedelta(days=1)
    final_day = end.astimezone(LOCAL).date()
    window = None
    while day <= final_day:
        interval = hours.get(str(day.weekday()))
        if interval:
            opens, closes = map(time.fromisoformat, interval)
            close_day = day if closes > opens else day + timedelta(days=1)
            opens_at = max(start, datetime.combine(day, opens, tzinfo=LOCAL))
            closes_at = min(end, datetime.combine(close_day, closes, tzinfo=LOCAL))
            if opens_at < closes_at:
                if window and opens_at <= window[1]:
                    window = (window[0], max(closes_at, window[1]))
                else:
                    if window:
                        yield window
                    window = (opens_at, closes_at)
        day += timedelta(days=1)
    if window:
        yield window


def within_weekly_hours(hours, start, end):
    if hours is None:
        return True
    if end <= start or end - start >= timedelta(days=7):
        return False
    return any(window == (start, end) for window in working_windows(hours, start, end))


def readiness(resource, check_in, cleaning_start=None):
    deadline = local_time(check_in, 14)
    start = cleaning_start or local_time(check_in, 12)
    ready = start + timedelta(minutes=resource.cleaning_minutes + resource.inspection_minutes)
    return ready, int((deadline - ready) // timedelta(minutes=1)), deadline


def free_windows(windows, blocks):
    for start, end in windows:
        for blocked_start, blocked_end in blocks:
            if blocked_end <= start:
                continue
            if blocked_start >= end:
                break
            if blocked_start > start:
                yield start, blocked_start
            start = max(start, blocked_end)
        if start < end:
            yield start, end


def alternative_starts(windows, preferred, duration):
    preferred = preferred.replace(second=0, microsecond=0)
    for start, end in windows:
        first = start.replace(second=0, microsecond=0)
        if first < start:
            first += MINUTE
        last = (end - duration).replace(second=0, microsecond=0)
        if last < first:
            continue
        closest = min(max(preferred, first), last)
        yield closest
        for step in range(1, ALTERNATIVE_LIMIT):
            for offset in (step * ALTERNATIVE_SPACING, -step * ALTERNATIVE_SPACING):
                shifted = closest + offset
                if first <= shifted <= last:
                    yield shifted


def alternative_slots(slot, earliest, latest, guest_count, now, booking_id=None, failed_resource_id=None):
    duration = slot.end_at - slot.start_at
    earliest = max(earliest, now, slot.start_at - ALTERNATIVE_HORIZON)
    latest = min(latest, slot.end_at + ALTERNATIVE_HORIZON)
    if duration <= timedelta(0) or latest - earliest < duration:
        return ()

    queryset = Resource.objects.filter(
        organization_id=slot.resource.organization_id, kind=slot.resource.kind, is_active=True,
    ).exclude(pk=failed_resource_id)
    if guest_count is not None:
        queryset = queryset.filter(Q(guest_capacity__isnull=True) | Q(guest_capacity__gte=guest_count))
    resources = {resource.pk: resource for resource in queryset}
    reservations = active_slots(now).filter(
        resource_id__in=resources, start_at__lt=latest, end_at__gt=earliest,
    )
    if booking_id is not None:
        reservations = reservations.exclude(booking_id=booking_id)
    blocks = defaultdict(list)
    for resource_id, start, end in reservations.values_list("resource_id", "start_at", "end_at"):
        blocks[resource_id].append((start, end))
    for resource_id, start, end in overlapping_outages(earliest, latest).filter(
        resource_id__in=resources,
    ).values_list("resource_id", "reported_at", "expected_end"):
        blocks[resource_id].append((start, end or latest))

    def rank(candidate):
        return (
            abs(candidate.start_at - slot.start_at),
            guest_count is not None and candidate.resource.guest_capacity is None,
            candidate.resource.pk != slot.resource.pk,
            candidate.start_at < slot.start_at,
            candidate.resource.pk,
        )

    choices = []
    for resource in resources.values():
        if resource.weekly_hours is not None and duration >= timedelta(days=7):
            continue
        windows = free_windows(working_windows(resource.weekly_hours, earliest, latest), sorted(blocks[resource.pk]))
        for start in alternative_starts(windows, slot.start_at, duration):
            if (resource.pk, start) != (slot.resource.pk, slot.start_at):
                choices.append(Slot(resource, start, start + duration))
    return tuple(nsmallest(ALTERNATIVE_LIMIT, choices, key=rank))


def evaluate_booking_request(
    *, cottage, check_in, check_out, guest_count=None, services=(),
    cleaning_start=None, booking_id=None, now=None, room=None, include_alternatives=True,
    require_future=True,
):
    from .services import active_blocks, blocking_bookings

    now = now or timezone.now()
    today = now.astimezone(LOCAL).date()
    room = room or Resource.objects.filter(cottage=cottage).first() or Resource(
        name=cottage.name, cottage=cottage, organization_id=cottage.organization_id,
        kind=Resource.Kind.COTTAGE,
    )
    ready, slack, deadline = readiness(room, check_in, cleaning_start)
    if cleaning_start is None:
        cleaned_at = CleaningTask.objects.filter(
            booking__cottage=cottage, booking__check_out=check_in, done_at__isnull=False,
        ).order_by("-done_at").values_list("done_at", flat=True).first()
        if cleaned_at:
            ready = cleaned_at + timedelta(minutes=room.inspection_minutes)
            slack = int((deadline - ready) // timedelta(minutes=1))
    end_of_stay = local_time(check_out, 12)
    hard, risk, alternatives = [], [], []
    if check_out <= check_in or (require_future and check_in < today):
        hard.append(("INVALID_DATE_RANGE", gettext("Выберите допустимые даты заезда и выезда.")))
    if guest_count is not None and guest_count < 1:
        hard.append(("CAPACITY_TOO_LOW", gettext("Укажите хотя бы одного гостя.")))

    occupied = blocking_bookings(
        Booking.objects.filter(cottage=cottage).exclude(pk=booking_id),
        check_in=check_in, check_out=check_out, now=now,
    ).exists()
    if occupied:
        hard.append(("RESOURCE_BUSY", gettext("Часть выбранных дат уже занята. Выберите другие даты.")))
    if active_blocks(cottage.cottageblock_set.all(), check_in=check_in, check_out=check_out).exists():
        hard.append(("RESOURCE_UNAVAILABLE", gettext("Владелец закрыл часть выбранных дат. Выберите другой период.")))

    room_slot = Slot(room, local_time(check_in), local_time(check_out))
    if room.pk and not occupied and overlap(room_slot, now, booking_id):
        hard.append(("RESOURCE_BUSY", gettext("Домик занят в выбранный период.")))
    slots = (room_slot, *services)
    seen_kinds = set()
    for slot in slots:
        resource = slot.resource
        if resource.kind in seen_kinds or resource.organization_id != cottage.organization_id:
            hard.append(("RESOURCE_UNAVAILABLE", gettext("Ресурс не относится к выбранному заказу.")))
            continue
        seen_kinds.add(resource.kind)
        too_small = guest_count is not None and resource.guest_capacity is not None and guest_count > resource.guest_capacity
        if too_small:
            hard.append(("CAPACITY_TOO_LOW", gettext("Вместимость ресурса «%(name)s» — %(capacity)s.") % {
                "name": resource.name, "capacity": resource.guest_capacity}))
        elif guest_count is not None and resource.pk == room.pk and room.guest_capacity is None:
            risk.append(("CAPACITY_UNKNOWN", gettext("Вместимость домика ещё не указана.")))
        is_addon = slot is not room_slot
        if is_addon and (
            timezone.is_naive(slot.start_at) or timezone.is_naive(slot.end_at)
            or slot.start_at < deadline or slot.end_at > end_of_stay or slot.start_at >= slot.end_at
            or (require_future and slot.start_at < now)
        ):
            hard.append(("INVALID_DATE_RANGE", gettext(
                "Услуга должна занимать действительный интервал между заездом и выездом.")))
            continue
        unavailable = not resource.is_active
        outage = resource.pk is not None and resource_outages(resource.pk, slot.start_at, slot.end_at).exists()
        outside_hours = is_addon and not within_weekly_hours(resource.weekly_hours, slot.start_at, slot.end_at)
        busy = is_addon and overlap(slot, now, booking_id)
        if unavailable:
            hard.append(("RESOURCE_UNAVAILABLE", gettext("Ресурс «%(name)s» недоступен.") % {"name": resource.name}))
        elif outage:
            hard.append(("RESOURCE_INCIDENT", gettext(
                "Ресурс «%(name)s» закрыт из-за инцидента.") % {"name": resource.name}))
        elif outside_hours:
            hard.append(("OUTSIDE_RESOURCE_HOURS", gettext(
                "Ресурс «%(name)s» не работает в выбранное время.") % {"name": resource.name}))
        elif busy:
            hard.append(("RESOURCE_BUSY", gettext(
                "Ресурс «%(name)s» занят в выбранное время.") % {"name": resource.name}))
        if is_addon and include_alternatives and (too_small or unavailable or outage or outside_hours or busy):
            alternatives.extend(alternative_slots(
                slot, deadline, end_of_stay, guest_count, now, booking_id,
                resource.pk if unavailable else None,
            ))
    if slack < 20:
        risk.append(("PREPARATION_CONFLICT", gettext("Запас времени на уборку и проверку меньше 20 минут.")))
    status = "INFEASIBLE" if hard else "AT_RISK" if risk else "FEASIBLE"
    return Feasibility(status, tuple(hard + risk), ready, slack, deadline, tuple(alternatives))


def lock_resources(cottage, services):
    room = cottage_resource(cottage)
    ids = {room.pk, *(slot.resource.pk for slot in services)}
    locked = {
        resource.pk: resource
        for resource in Resource.objects.select_for_update().filter(
            organization_id=cottage.organization_id, pk__in=ids,
        ).order_by("pk")
    }
    if ids != locked.keys():
        from .services import BookingRejected

        raise BookingRejected(gettext("Ресурс недоступен для этого заказа."))
    return locked[room.pk], tuple(Slot(locked[s.resource.pk], s.start_at, s.end_at) for s in services)


def require_feasible(result):
    if result.status == "INFEASIBLE":
        from .services import BookingRejected

        raise BookingRejected(result.reasons[0][1])


def reserve_promises(booking, services=(), *, require_future=True):
    room, services = lock_resources(booking.cottage, services)
    result = evaluate_booking_request(
        cottage=booking.cottage, check_in=booking.check_in, check_out=booking.check_out,
        guest_count=booking.guest_count, services=services, cleaning_start=booking.planned_cleaning_start,
        booking_id=booking.pk, room=room, include_alternatives=False,
        require_future=require_future,
    )
    require_feasible(result)
    held = booking.status == Booking.Status.HOLD
    status = ResourceReservation.Status.HELD if held else ResourceReservation.Status.CONFIRMED
    slots = (Slot(room, local_time(booking.check_in), local_time(booking.check_out)), *services)
    ResourceReservation.objects.bulk_create([
        ResourceReservation(
            resource=slot.resource, booking=booking, start_at=slot.start_at, end_at=slot.end_at,
            status=status, source=ResourceReservation.Source.BOOKING,
            hold_expires_at=booking.hold_expires_at if held else None,
        ) for slot in slots
    ])
    base = [
        (Promise.Kind.ACCESS, room, result.deadline, Promise.State.PLANNED),
        (Promise.Kind.CLEANLINESS, room, result.deadline,
         Promise.State.AT_RISK if result.slack_minutes < 20 else Promise.State.PLANNED),
    ]
    kinds = {Resource.Kind.SAUNA: Promise.Kind.SAUNA, Resource.Kind.TRANSPORT: Promise.Kind.TRANSFER}
    for service in services:
        base.append((kinds.get(service.resource.kind, Promise.Kind.OTHER), service.resource,
                     service.start_at, Promise.State.PLANNED))
    for kind, resource, due, state in base:
        promise, _ = Promise.objects.get_or_create(
            booking=booking, kind=kind, defaults={"title": kind.label, "due_at": due, "state": state},
        )
        promise.resources.add(resource)


def recheck_slots(booking, check_in, check_out):
    existing = list(booking.resource_reservations.filter(
        status__in=(ResourceReservation.Status.HELD, ResourceReservation.Status.CONFIRMED),
    ).select_related("resource"))
    services = [Slot(row.resource, row.start_at, row.end_at) for row in existing
                if row.resource.kind != Resource.Kind.COTTAGE]
    if booking.status == Booking.Status.HOLD and any(slot.start_at < timezone.now() for slot in services):
        from .services import BookingRejected

        raise BookingRejected(gettext("Время начала услуги уже прошло. Создайте новый резерв."))
    room, services = lock_resources(booking.cottage, services)
    result = evaluate_booking_request(
        cottage=booking.cottage, check_in=check_in, check_out=check_out,
        guest_count=booking.guest_count, services=services, booking_id=booking.pk, room=room,
        cleaning_start=booking.planned_cleaning_start, include_alternatives=False, require_future=False,
    )
    require_feasible(result)
    return existing


@transaction.atomic
def schedule_maintenance(resources, resource_id, start_at, end_at, actor_id):
    from .services import BookingRejected

    resource = resources.exclude(kind=Resource.Kind.COTTAGE).select_for_update().get(pk=resource_id)
    now = timezone.now()
    if start_at < now or end_at <= start_at:
        raise BookingRejected("Выберите будущий период обслуживания и более позднее время окончания.")
    existing = ResourceReservation.objects.filter(
        resource=resource, start_at=start_at, end_at=end_at,
        source=ResourceReservation.Source.MAINTENANCE, status=ResourceReservation.Status.CONFIRMED,
    ).first()
    if existing:
        return existing
    if overlap(Slot(resource, start_at, end_at), now):
        raise BookingRejected("В этот период ресурс уже занят. Выберите другое время.")
    return ResourceReservation.objects.create(
        resource=resource, actor_id=actor_id, start_at=start_at, end_at=end_at,
        source=ResourceReservation.Source.MAINTENANCE, status=ResourceReservation.Status.CONFIRMED,
    )
