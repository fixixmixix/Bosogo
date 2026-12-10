from collections import defaultdict
from uuid import NAMESPACE_URL, uuid5

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from django.utils.translation import gettext_lazy

from .booking_terms import record_baseline, record_terms
from .models import (
    Booking, BookingTermsVersion, Cottage, Incident, IncidentImpact, IncidentRecovery, Membership, Promise, Resource,
    ResourceReservation,
)
from .notifications import enqueue_incident_notice
from .promises import Slot, active_slots, alternative_slots, local_time, overlap, resource_outages, within_weekly_hours
from .services import BookingRejected, lock_managed_booking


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


RECOVERABLE_SERVICES = {Resource.Kind.SAUNA: Promise.Kind.SAUNA, Resource.Kind.TRANSPORT: Promise.Kind.TRANSFER}


def outage_replacements(incident, original, now):
    if original.resource.kind not in RECOVERABLE_SERVICES or original.end_at <= now:
        return ()
    if original.booking.status != Booking.Status.CONFIRMED or not active_impacts(
        incident.impacts.filter(reservation=original),
    ).exists():
        return ()
    booking = original.booking
    return alternative_slots(
        Slot(original.resource, original.start_at, original.end_at),
        local_time(booking.check_in, 14), local_time(booking.check_out, 12),
        booking.guest_count, now, failed_resource_id=incident.resource_id,
    )


@transaction.atomic
def apply_outage_replacement(user_id, incident_id, original_id, *, resource_id, start, end, consent_note):
    incident = owner_incidents(user_id).get(pk=incident_id)
    original = ResourceReservation.objects.select_related("booking").get(
        pk=original_id, pk__in=incident.impacts.values("reservation_id"),
        booking__cottage__organization_id=incident.resource.organization_id,
    )
    cottage, booking = lock_managed_booking(user_id, original.booking.reference)
    Membership.objects.select_for_update(of=("self",)).get(
        organization_id=cottage.organization_id, user_id=user_id, role=Membership.Role.OWNER, user__is_active=True,
    )
    resources = {
        resource.pk: resource for resource in Resource.objects.select_for_update().filter(
            pk__in=[original.resource_id, resource_id], organization_id=cottage.organization_id,
        ).order_by("pk")
    }
    if original.resource_id not in resources or resource_id not in resources or original.resource_id == resource_id:
        raise BookingRejected(gettext_lazy("Выберите другой ресурс этой организации."))
    original = booking.resource_reservations.select_for_update().get(pk=original_id)
    incident = owner_incidents(user_id).get(pk=incident_id, resource_id=original.resource_id)
    consent_note = consent_note.strip()
    if not 1 <= len(consent_note) <= 300:
        raise BookingRejected(gettext_lazy("Запишите, когда и как гость согласился на замену."))
    previous = IncidentRecovery.objects.filter(original=original).select_related("replacement").first()
    if previous:
        if (previous.incident_id, previous.replacement.resource_id, previous.replacement.start_at,
                previous.replacement.end_at, previous.consent_note) == (
            incident.pk, resource_id, start, end, consent_note,
        ):
            return previous
        raise BookingRejected(gettext_lazy("Этот слот уже заменён. Откройте историю инцидента."))
    now = timezone.now()
    failed = resources[original.resource_id]
    target = resources[resource_id]
    if (booking.status != Booking.Status.CONFIRMED or original.status != ResourceReservation.Status.CONFIRMED
            or original.end_at <= now or not active_impacts(incident.impacts.filter(reservation=original)).exists()):
        raise BookingRejected(gettext_lazy("Этот слот больше недоступен для восстановления."))
    if (failed.kind not in RECOVERABLE_SERVICES or target.kind != failed.kind or not target.is_active
            or timezone.is_naive(start) or timezone.is_naive(end)
            or start < max(now, local_time(booking.check_in, 14)) or end > local_time(booking.check_out, 12)
            or end <= start or end - start != original.end_at - original.start_at):
        raise BookingRejected(gettext_lazy("Вариант замены больше не подходит. Обновите список."))
    if (booking.guest_count is not None and target.guest_capacity is not None
            and booking.guest_count > target.guest_capacity):
        raise BookingRejected(gettext_lazy("У заменяющего ресурса недостаточная вместимость."))
    if (not within_weekly_hours(target.weekly_hours, start, end)
            or resource_outages(target.pk, start, end).exists()
            or overlap(Slot(target, start, end), now)):
        raise BookingRejected(gettext_lazy("Выбранный слот больше недоступен. Обновите список."))

    promise = booking.promises.select_for_update(no_key=True).get(
        kind=RECOVERABLE_SERVICES[failed.kind], resources=failed,
    )
    if promise.state in (Promise.State.FULFILLED, Promise.State.WAIVED):
        raise BookingRejected(gettext_lazy("Услуга уже закрыта. Изменение слота недоступно."))
    record_baseline(booking)
    replacement = booking.resource_reservations.create(
        resource=target, actor_id=user_id, start_at=start, end_at=end,
        status=ResourceReservation.Status.CONFIRMED, source=ResourceReservation.Source.BOOKING,
    )
    original.status = ResourceReservation.Status.CANCELLED
    original.save(update_fields=["status"])
    promise.resources.remove(failed)
    promise.resources.add(target)
    promise.due_at = start
    promise.version += 1
    promise.state = Promise.State.PLANNED
    promise.verified_by = promise.verified_at = promise.verification_valid_until = None
    promise.save(update_fields=[
        "due_at", "version", "state", "verified_by", "verified_at", "verification_valid_until", "updated_at",
    ])
    record_terms(booking, BookingTermsVersion.Reason.REPLACEMENT)
    return IncidentRecovery.objects.create(
        incident=incident, original=original, replacement=replacement, consent_note=consent_note, applied_by_id=user_id,
    )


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
        raise BookingRejected(gettext_lazy("Добавьте описание сбоя до 500 символов."))
    previous = resource.outages.filter(request_key=request_key).first()
    if previous:
        if (previous.description, previous.expected_end) != (description, expected_end):
            raise BookingRejected(gettext_lazy("Эта форма уже отправлена. Откройте новую форму инцидента."))
        return previous
    now = timezone.now()
    if expected_end and expected_end <= now:
        raise BookingRejected(gettext_lazy("Укажите будущее время восстановления или оставьте поле пустым."))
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
