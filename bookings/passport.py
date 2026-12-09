from datetime import timedelta
from uuid import UUID

from django.conf import settings
from django.core import signing
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from .models import Booking, Resource, ResourceReservation
from .readiness import assess, can_check, latest_cottage_incident, preparation, with_latest_evidence


PASSPORT_SALT = "bookings.guest-passport"
PASSPORT_TTL = timedelta(days=7)


def passport_available(booking, now):
    return (
        settings.BOSOGO_PROMISE_ENGINE_ENABLED
        and booking.guest_anonymized_at is None
        and can_check(booking, now)
    )


def passport_link(request, booking):
    if not passport_available(booking, timezone.now()) or not booking.promises.exists():
        return ""
    token = signing.dumps(str(booking.reference), salt=PASSPORT_SALT)
    return request.build_absolute_uri(reverse("guest_passport", args=[token]))


@never_cache
@require_safe
def guest_passport(request, token):
    if not settings.BOSOGO_PROMISE_ENGINE_ENABLED or len(token) > 160:
        raise Http404
    try:
        reference = UUID(signing.loads(token, salt=PASSPORT_SALT, max_age=PASSPORT_TTL))
    except (signing.BadSignature, ValueError, TypeError, AttributeError) as error:
        raise Http404 from error
    booking = get_object_or_404(Booking.objects.select_related("cottage__resource"), reference=reference)
    now = timezone.now()
    if not passport_available(booking, now):
        raise Http404

    services = booking.resource_reservations.filter(
        status=ResourceReservation.Status.CONFIRMED,
        resource__kind__in=(Resource.Kind.SAUNA, Resource.Kind.TRANSPORT),
    ).order_by("start_at", "pk").values("resource__name", "start_at", "end_at")
    prep = preparation(booking, now)
    incident_at = latest_cottage_incident(booking)
    promises = list(with_latest_evidence(booking.promises.order_by("due_at", "pk")))
    if not promises:
        raise Http404
    response = render(request, "bookings/guest_passport.html", {
        "cottage_name": booking.cottage.name,
        "check_in": booking.check_in,
        "check_out": booking.check_out,
        "services": services,
        "readiness": [
            (promise.get_kind_display(), assess(promise, prep, incident_at, now)[0])
            for promise in promises
        ],
    })
    response["Referrer-Policy"] = "no-referrer"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response
