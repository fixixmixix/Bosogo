from collections import defaultdict
from uuid import NAMESPACE_URL, uuid5

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from .models import Booking, Cottage, Incident, IncidentImpact, Membership, Promise, Resource, ResourceReservation
from .notifications import enqueue_incident_notice
from .promises import active_slots
from .services import BookingRejected


def owner_incidents(user_id):
    return Incident.objects.filter(
        resource__organization__membership__user_id=user_id,
        resource__organization__membership__role=Membership.Role.OWNER,
        resource__organization__membership__user__is_active=True,
    )


def active_impacts(impacts):
    return impacts.filter(
        incident__resolved_at__isnull=True, reservation__end_at__gt=F("incident__reported_at"),
        reservation__status__in=(ResourceReservation.Status.CONFIRMED, ResourceReservation.Status.HELD),
    ).filter(Q(incident__expected_end__isnull=True) | Q(reservation__start_at__lt=F("incident__expected_end")))


def impacted_bookings(incident):
    return Booking.objects.filter(pk__in=incident.impacts.values("reservation__booking_id"))


def staff_outage_resources(chat_id):
    return Resource.objects.filter(is_active=True).filter(
        Q(
            cottage__cleaner__telegram_chat_id=chat_id,
            cottage__cleaner__role=Membership.Role.CLEANER,
            cottage__cleaner__user__is_active=True,
            cottage__cleaner__organization_id=F("organization_id"),
            cottage__organization_id=F("organization_id"),
        ) | Q(
            staff_member__telegram_chat_id=chat_id,
            staff_member__role=Membership.Role.CLEANER,
            staff_member__user__is_active=True,
            staff_member__organization_id=F("organization_id"),
        )
    )


@transaction.atomic
def report_staff_outage(resource_id, chat_id, message_id, description):
    resources = staff_outage_resources(chat_id)
    cottage_id = resources.values_list("cottage_id", flat=True).get(pk=resource_id)
    if cottage_id is not None:
        cottage = Cottage.objects.select_for_update().get(pk=cottage_id)
    resource = resources.select_for_update(of=("self",)).get(pk=resource_id, cottage_id=cottage_id)
    member_id = cottage.cleaner_id if cottage_id is not None else resource.staff_member_id
    member = Membership.objects.select_for_update(of=("self",)).get(
        pk=member_id, telegram_chat_id=chat_id, role=Membership.Role.CLEANER,
        organization_id=resource.organization_id, user__is_active=True,
    )
    return record_outage(
        resource, actor_id=member.user_id, description=description, expected_end=None,
        request_key=uuid5(NAMESPACE_URL, f"bosogo:staff-outage:{chat_id}:{message_id}"),
    )


@transaction.atomic
def report_outage(resources, resource_id, *, actor_id, request_key, description, expected_end):
    resource = resources.select_for_update(of=("self",)).get(pk=resource_id)
    return record_outage(
        resource, actor_id=actor_id, request_key=request_key, description=description, expected_end=expected_end,
    )


def record_outage(resource, *, actor_id, request_key, description, expected_end):
    description = description.strip()
    if not 1 <= len(description) <= 500:
        raise BookingRejected("Добавьте описание сбоя до 500 символов.")
    previous = resource.outages.filter(request_key=request_key).first()
    if previous:
        if (previous.description, previous.expected_end) != (description, expected_end):
            raise BookingRejected("Эта форма уже отправлена. Откройте новую форму инцидента.")
        return previous
    now = timezone.now()
    if expected_end and expected_end <= now:
        raise BookingRejected("Укажите будущее время восстановления или оставьте поле пустым.")
    incident = resource.outages.create(
        request_key=request_key, description=description, reported_by_id=actor_id, reported_at=now,
        expected_end=expected_end,
    )
    reservations = active_slots(now).filter(
        resource=resource, end_at__gt=now, booking__status__in=(Booking.Status.HOLD, Booking.Status.CONFIRMED),
        booking__cottage__organization_id=resource.organization_id,
    )
    if expected_end is not None:
        reservations = reservations.filter(start_at__lt=expected_end)
    rows = list(reservations.values_list("pk", "booking_id"))
    links = defaultdict(list)
    for promise_id, booking_id in Promise.objects.filter(
        resources=resource, booking_id__in={booking_id for _, booking_id in rows},
    ).values_list("pk", "booking_id"):
        links[booking_id].append(promise_id)
    IncidentImpact.objects.bulk_create([
        IncidentImpact(incident=incident, reservation_id=reservation_id, promise_id=promise_id)
        for reservation_id, booking_id in rows
        for promise_id in links.get(booking_id, (None,))
    ])
    enqueue_incident_notice(incident)
    return incident


@transaction.atomic
def resolve_outage(resources, incident_id, *, actor_id):
    scoped = owner_incidents(actor_id)
    resource_id = scoped.values_list("resource_id", flat=True).get(pk=incident_id)
    resources.select_for_update().get(pk=resource_id)
    incident = scoped.get(pk=incident_id)
    if incident.resolved_at is None:
        incident.resolved_at = timezone.now()
        incident.resolved_by_id = actor_id
        incident.save(update_fields=["resolved_at", "resolved_by"])
