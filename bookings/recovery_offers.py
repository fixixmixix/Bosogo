from datetime import timedelta

from django.db import transaction
from django.db.models import Exists, F, OuterRef
from django.utils import timezone
from django.utils.translation import gettext_lazy

from .models import Booking, IncidentImpact, RecoveryOffer, ResourceReservation
from .readiness import can_check
from .resource_incidents import (
    RECOVERABLE_SERVICES, active_impacts, apply_outage_replacement, outage_replacements, owner_incidents,
)
from .services import BookingRejected, lock_managed_booking


OFFER_TTL = timedelta(hours=24)


def available_offers(offers, now):
    impacts = active_impacts(IncidentImpact.objects.filter(
        incident_id=OuterRef("incident_id"), reservation_id=OuterRef("original_id"),
    ))
    return offers.filter(
        superseded_at__isnull=True, expires_at__gt=now, start_at__gt=now,
        original__end_at__gt=now, original__status=ResourceReservation.Status.CONFIRMED,
        promise_version=F("promise__version"), recovery__isnull=True,
    ).filter(Exists(impacts))


@transaction.atomic
def publish_offer(user_id, incident_id, original, *, resource_id, start, end):
    _, booking = lock_managed_booking(user_id, original.booking.reference)
    incident = owner_incidents(user_id).get(pk=incident_id)
    original = booking.resource_reservations.select_related("resource", "booking").get(pk=original.pk)
    now = timezone.now()
    slot = next((slot for slot in outage_replacements(incident, original, now)
                 if (slot.resource.pk, slot.start_at, slot.end_at) == (resource_id, start, end)), None)
    if slot is None:
        raise BookingRejected(gettext_lazy("Вариант больше недоступен. Выберите другой слот."))
    promise = booking.promises.get(kind=RECOVERABLE_SERVICES[original.resource.kind], resources=original.resource_id)
    current = available_offers(RecoveryOffer.objects.filter(original=original), now).first()
    if current and (current.incident_id, current.target_id, current.start_at, current.end_at) == (
        incident_id, resource_id, start, end,
    ):
        return current
    RecoveryOffer.objects.filter(original=original, superseded_at__isnull=True).update(superseded_at=now)
    return RecoveryOffer.objects.create(
        incident=incident, original=original, target=slot.resource, promise=promise,
        promise_version=promise.version, start_at=start, end_at=end, offered_by_id=user_id,
        expires_at=min(now + OFFER_TTL, start),
    )


@transaction.atomic
def accept_offer(booking_id, offer_id):
    booking = Booking.objects.select_for_update(no_key=True).get(pk=booking_id)
    now = timezone.now()
    if booking.guest_anonymized_at or not can_check(booking, now):
        raise BookingRejected(gettext_lazy("Бронь больше недоступна."))
    offer = available_offers(RecoveryOffer.objects.filter(original__booking_id=booking.pk), now).get(pk=offer_id)
    if offer.accepted_at is None:
        offer.accepted_at = now
        offer.save(update_fields=["accepted_at"])


@transaction.atomic
def apply_accepted_offer(user_id, incident_id, original, offer_id):
    _, booking = lock_managed_booking(user_id, original.booking.reference)
    incident = owner_incidents(user_id).get(pk=incident_id)
    offer = RecoveryOffer.objects.get(pk=offer_id, incident=incident, original=original, original__booking=booking)
    existing = getattr(offer, "recovery", None)
    if existing is not None:
        return existing
    if not available_offers(RecoveryOffer.objects.filter(pk=offer.pk, accepted_at__isnull=False), timezone.now()).exists():
        raise BookingRejected(gettext_lazy("Нужно действующее согласие гостя на этот вариант."))
    recovery = apply_outage_replacement(
        user_id, incident_id, original.pk, resource_id=offer.target_id, start=offer.start_at, end=offer.end_at,
        consent_note=gettext_lazy("Гость подтвердил замену в паспорте брони."),
    )
    recovery.offer = offer
    recovery.save(update_fields=["offer"])
    return recovery
