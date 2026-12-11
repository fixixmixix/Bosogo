import math
import uuid
from datetime import UTC, date, timedelta

from django.conf import settings
from django.db import OperationalError, connection
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import get_language, gettext
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_safe

from .forms import StorefrontBookingForm
from .availability import busy_nights, free_weekends, range_free
from .demo_address import DEMO_SLUG, LEGACY_DEMO_SLUG
from .gallery import demo_gallery
from .models import Booking, Cottage, Resource, ResourceReservation
from .services import BookingRejected, reserve, stay_price
from .storefront_limits import consume_storefront_attempt


@require_safe
def health(request):
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
    except OperationalError:
        return JsonResponse({"status": "database_unavailable"}, status=503)
    return JsonResponse({"status": "ok"})


@require_safe
def app_manifest(request):
    """Lets an owner add the cabinet to the phone's home screen; it then opens full screen."""
    icons = [
        {"src": static(f"bookings/icon-{size}.png"), "sizes": f"{size}x{size}", "type": "image/png"}
        for size in (192, 512)
    ]
    icons.append({"src": static("bookings/icon.svg"), "sizes": "any", "type": "image/svg+xml"})
    response = JsonResponse({
        "name": gettext("Bosogo — кабинет владельца"),
        "short_name": "Bosogo",
        "lang": get_language(),
        "start_url": "/owner/",
        "scope": "/owner/",
        "display": "standalone",
        "background_color": "#f3f2ed",
        "theme_color": "#14291f",
        "icons": icons,
    }, json_dumps_params={"ensure_ascii": False})
    response["Content-Type"] = "application/manifest+json"
    response["Cache-Control"] = "public, max-age=86400"
    return response


@require_GET
def demo(request):
    cottage = get_object_or_404(Cottage, slug=DEMO_SLUG, is_published=True, is_demo=True)
    return redirect("storefront", slug=cottage.slug)


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def storefront(request, slug):
    if slug == LEGACY_DEMO_SLUG and request.method != "POST":
        target = reverse("storefront", kwargs={"slug": DEMO_SLUG})
        query = request.META.get("QUERY_STRING")
        return redirect(f"{target}?{query}" if query else target)
    cottage = get_object_or_404(
        Cottage.objects.select_related("organization__subscription"), slug=slug, is_published=True,
    )
    if request.method == "POST":
        retry_after = consume_storefront_attempt(request)
        if retry_after is not None:
            response = render(
                request, "bookings/storefront_limited.html", {"cottage": cottage, "retry_after": retry_after},
                status=429,
            )
            response["Retry-After"] = str(retry_after)
            return response
    today = timezone.localdate()
    subscription = getattr(cottage.organization, "subscription", None)
    paused = bool(subscription and subscription.public_reservations_paused(today))
    resources = None
    if settings.BOSOGO_PROMISE_ENGINE_ENABLED:
        resources = Resource.objects.filter(
            organization_id=cottage.organization_id, is_active=True,
            kind__in=(Resource.Kind.SAUNA, Resource.Kind.TRANSPORT),
        )
    availability = busy_nights(cottage, today)
    initial = {
        "request_key": uuid.uuid4(),
        "source": StorefrontBookingForm.normalize_source(request.GET.get("utm_source", "")),
    }
    # A link may carry dates (?check_in=2027-01-01&check_out=2027-01-03); keep them only while they are bookable.
    wanted = (parse_day(request.GET.get("check_in")), parse_day(request.GET.get("check_out")))
    if range_free(availability, today, *wanted):
        initial["check_in"], initial["check_out"] = wanted
    form = StorefrontBookingForm(
        request.POST if request.method == "POST" else None,
        initial=initial,
        label_suffix="",
        resources=resources,
    )
    form.fields["check_in"].widget.attrs["min"] = today.isoformat()
    form.fields["check_out"].widget.attrs["min"] = (today + timedelta(days=1)).isoformat()
    status = 200

    if request.method == "POST":
        if form.is_valid():
            try:
                booking = reserve(cottage.pk, **form.cleaned_data)
            except Cottage.DoesNotExist as error:
                raise Http404 from error
            except BookingRejected as error:
                form.add_error(None, str(error))
                status = 409
            else:
                response = redirect("reservation", reference=booking.reference)
                response.status_code = 303
                return response
        else:
            status = 400

    return render(
        request, "bookings/storefront.html", {"cottage": cottage, "form": form, "paused": paused,
         "gallery": demo_gallery() if cottage.is_demo else (),
         "availability": availability, "weekends": [(a, b, stay_price(cottage, a, b)) for a, b in free_weekends(availability, today)]}, status=status
    )


@never_cache
@require_safe
def reservation(request, reference):
    booking = get_object_or_404(Booking.objects.select_related("cottage"), reference=reference)
    remaining = booking.hold_expires_at - timezone.now()
    active_hold = booking.status == Booking.Status.HOLD and remaining > timedelta(0)
    nights = (booking.check_out - booking.check_in).days
    if booking.status == Booking.Status.HOLD:
        state = "hold" if active_hold else "expired"
    else:
        state = booking.status
    retry_link = ""
    if state in ("expired", "cancelled") and booking.cottage.is_published:
        today = timezone.localdate()
        if range_free(busy_nights(booking.cottage, today), today, booking.check_in, booking.check_out):
            retry_link = f"{reverse('storefront', args=[booking.cottage.slug])}?check_in={booking.check_in:%Y-%m-%d}&check_out={booking.check_out:%Y-%m-%d}"
    response = render(
        request,
        "bookings/reservation.html",
        {
            "booking": booking,
            "state": state,
            "nights": nights_label(nights),
            "photo": "bookings/cabin/exterior-900.webp" if booking.cottage.is_demo else None,
            "active_hold": active_hold,
            "retry_link": retry_link,
            "hold_remaining_ms": math.ceil(remaining / timedelta(milliseconds=1)) if active_hold else 0,
            "services": booking.resource_reservations.exclude(
                resource__kind=Resource.Kind.COTTAGE,
            ).filter(status=ResourceReservation.Status.HELD if active_hold
                     else ResourceReservation.Status.CONFIRMED).select_related("resource").order_by("start_at", "pk")
            if active_hold or booking.status == Booking.Status.CONFIRMED else (),
        },
    )
    response["Referrer-Policy"] = "strict-origin"
    return response


def parse_day(value):
    """A YYYY-MM-DD query value as a date, or None for anything else."""
    if not value or len(value) != 10:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def ics_text(value):
    """Escape text for an iCalendar property value."""
    return str(value).replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


@require_safe
def reservation_calendar(request, reference):
    """The stay as an all-day event the guest can add to a phone calendar."""
    booking = get_object_or_404(Booking.objects.select_related("cottage"), reference=reference)
    now = timezone.now()
    active_hold = booking.status == Booking.Status.HOLD and booking.hold_expires_at > now
    if not (active_hold or booking.status == Booking.Status.CONFIRMED):
        raise Http404
    page = request.build_absolute_uri(reverse("reservation", args=[booking.reference]))
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Bosogo//Reservation//RU", "CALSCALE:GREGORIAN", "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{booking.reference}@bosogo",
        f"DTSTAMP:{now.astimezone(UTC):%Y%m%dT%H%M%SZ}",
        f"DTSTART;VALUE=DATE:{booking.check_in:%Y%m%d}",
        f"DTEND;VALUE=DATE:{booking.check_out:%Y%m%d}",
        f"SUMMARY:{ics_text(gettext('Отдых: {name}').format(name=booking.cottage.name))}",
        f"LOCATION:{ics_text(booking.cottage.location)}",
        f"DESCRIPTION:{ics_text(gettext('Ваша бронь в Bosogo. Подробности: {link}').format(link=page))}",
        f"URL:{page}",
        "TRANSP:TRANSPARENT",
        "END:VEVENT", "END:VCALENDAR",
    ]
    response = HttpResponse("\r\n".join(lines) + "\r\n", content_type="text/calendar; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="bosogo-booking.ics"'
    response["Referrer-Policy"] = "strict-origin"
    return response


def nights_label(count):
    """Russian has three forms ("1 ночь", "3 ночи", "5 ночей"); English has two ("1 night", "21 nights")."""
    if (get_language() or "").startswith("en"):
        word = gettext("ночь") if count == 1 else gettext("ночей")
    elif count % 10 == 1 and count % 100 != 11:
        word = gettext("ночь")
    elif 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        word = gettext("ночи")
    else:
        word = gettext("ночей")
    return f"{count} {word}"
