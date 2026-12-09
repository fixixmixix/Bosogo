from django.utils.dateparse import parse_datetime

from .models import BookingTermsVersion, Resource, ResourceReservation


def confirmed_services(booking):
    return booking.resource_reservations.filter(
        status=ResourceReservation.Status.CONFIRMED,
        resource__kind__in=(Resource.Kind.SAUNA, Resource.Kind.TRANSPORT),
    ).order_by("start_at", "pk").select_related("resource")


def record_terms(booking, reason):
    """Call within the transaction that creates or locks the booking."""
    previous = booking.terms_versions.order_by("-number").first()
    data = {
        "check_in": booking.check_in,
        "check_out": booking.check_out,
        "total_price": booking.total_price,
        "service_slots": [
            {
                "resource_id": slot.resource_id,
                "name": slot.resource.name,
                "start_at": slot.start_at.isoformat(),
                "end_at": slot.end_at.isoformat(),
            }
            for slot in confirmed_services(booking)
        ],
    }
    if previous and all(getattr(previous, field) == value for field, value in data.items()):
        return previous
    return booking.terms_versions.create(
        number=previous.number + 1 if previous else 1,
        reason=reason,
        **data,
    )


def record_baseline(booking):
    if not booking.terms_versions.exists():
        record_terms(booking, BookingTermsVersion.Reason.BASELINE)


def snapshot_services(version):
    return [
        {"name": slot["name"], "start_at": parse_datetime(slot["start_at"]), "end_at": parse_datetime(slot["end_at"])}
        for slot in version.service_slots
    ]
