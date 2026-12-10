from datetime import timedelta
from uuid import UUID

from django.conf import settings
from django.core import signing
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .booking_terms import confirmed_services, snapshot_services
from .models import Booking, RecoveryOffer
from .readiness import assess, can_check, latest_cottage_incident, preparation, with_latest_evidence
from .recovery_offers import accept_offer, available_offers
from .services import BookingRejected


PASSPORT_SALT = "bookings.guest-passport"
PASSPORT_TTL = timedelta(days=7)
# Send only the origin of this bearer URL while retaining a valid Origin on form POSTs.
PASSPORT_REFERRER_POLICY = "strict-origin"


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
@require_http_methods(["GET", "HEAD", "POST"])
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

    error_message = ""
    status = 200
    if request.method == "POST":
        try:
            offer_id = int(request.POST.get("offer_id", ""))
            if not 0 < offer_id <= 2**63 - 1:
                raise ValueError
            accept_offer(booking.pk, offer_id)
        except (TypeError, ValueError, RecoveryOffer.DoesNotExist, Booking.DoesNotExist, BookingRejected):
            error_message = gettext("Предложение больше недоступно. Свяжитесь с владельцем.")
            status = 409
        else:
            response = redirect("guest_passport", token=token)
            response.status_code = 303
            response["Referrer-Policy"] = PASSPORT_REFERRER_POLICY
            return response

    offers = RecoveryOffer.objects.filter(original__booking=booking).select_related("target", "original__resource")
    versions = list(booking.terms_versions.order_by("-number")[:11])
    current = versions[0] if versions else None
    services = snapshot_services(current) if current else [
        {"name": slot.resource.name, "start_at": slot.start_at, "end_at": slot.end_at}
        for slot in confirmed_services(booking)
    ]
    prep = preparation(booking, now)
    incident_at = latest_cottage_incident(booking)
    promises = list(with_latest_evidence(booking.promises.order_by("due_at", "pk")))
    if not promises:
        raise Http404
    response = render(request, "bookings/guest_passport.html", {
        "cottage_name": booking.cottage.name,
        "terms": current or booking,
        "services": services,
        "history": [(version, snapshot_services(version)) for version in versions[1:]],
        "offers": available_offers(offers, now).order_by("start_at", "pk"),
        "applied_offers": offers.filter(recovery__isnull=False).order_by("-recovery__applied_at"),
        "error_message": error_message,
        "readiness": [
            (promise.get_kind_display(), assess(promise, prep, incident_at, now)[0])
            for promise in promises
        ],
    }, status=status)
    response["Referrer-Policy"] = PASSPORT_REFERRER_POLICY
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response
