from datetime import UTC, time, timedelta
from uuid import UUID, uuid4

from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db import transaction
from django.db.models import Count, Max
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from .dashboard import owned_cottages
from .models import Booking, Cottage, CottageBlock
from .promises import local_time, resource_outages


FEED_SALT = "bookings.cottage-calendar-feed"
OPEN_ENDED_HORIZON = timedelta(days=365)


def feed_signer():
    return signing.Signer(salt=FEED_SALT, sep=".")


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def cottage_feed_settings(request, cottage_id):
    if not 0 < cottage_id <= 2**63 - 1:
        raise Http404
    scope = owned_cottages(request.user)
    if request.method == "POST":
        action = request.POST.get("action")
        if action not in ("enable", "rotate", "revoke"):
            raise Http404
        with transaction.atomic():
            cottage = get_object_or_404(scope.select_for_update(of=("self",)), pk=cottage_id)
            if action != "enable" or cottage.calendar_feed_key is None:
                cottage.calendar_feed_key = None if action == "revoke" else uuid4()
                cottage.save(update_fields=["calendar_feed_key"])
        return redirect("owner_cottage_calendar_feed", cottage_id=cottage_id)

    cottage = get_object_or_404(scope, pk=cottage_id)
    url = ""
    if cottage.calendar_feed_key:
        token = feed_signer().sign(cottage.calendar_feed_key.hex)
        url = request.build_absolute_uri(reverse("cottage_calendar_feed", args=[token]))
    response = render(request, "bookings/owner_cottage_calendar_feed.html", {"cottage": cottage, "url": url})
    response["Referrer-Policy"] = "no-referrer"
    return response


def busy_intervals(cottage, today):
    bookings = Booking.objects.filter(
        cottage=cottage, status=Booking.Status.CONFIRMED, check_out__gt=today,
    ).annotate(last_move=Max("date_changes__changed_at"), sequence=Count("date_changes"))
    for pk, start, end, created, last_move, sequence in bookings.values_list(
        "pk", "check_in", "check_out", "created_at", "last_move", "sequence",
    ).iterator():
        yield start, end, "booking", pk, last_move or created, sequence

    for pk, start, end, created in CottageBlock.objects.filter(
        cottage=cottage, reopened_at__isnull=True, check_out__gt=today,
    ).values_list("pk", "check_in", "check_out", "created_at").iterator():
        yield start, end, "closure", pk, created, 0

    resource = getattr(cottage, "resource", None)
    if resource is None:
        return
    horizon = today + OPEN_ENDED_HORIZON
    if not resource.is_active:
        yield today, horizon, "inactive", resource.pk, local_time(today), today.toordinal()
    for pk, reported_at, expected_end in resource_outages(
        resource.pk, local_time(today), local_time(horizon),
    ).values_list("pk", "reported_at", "expected_end").iterator():
        start = timezone.localdate(reported_at)
        if expected_end is None:
            yield start, horizon, "outage", pk, max(reported_at, local_time(today)), (today - start).days
        else:
            end = timezone.localtime(expected_end)
            last_day = end.date() + timedelta(days=end.time() != time.min)
            yield start, last_day, "outage", pk, reported_at, 0


@never_cache
@require_safe
def cottage_calendar_feed(request, token):
    if len(token) > 100:
        raise Http404
    try:
        key = UUID(hex=feed_signer().unsign(token))
    except (ValueError, signing.BadSignature) as error:
        raise Http404 from error
    cottage = get_object_or_404(Cottage.objects.select_related("resource"), calendar_feed_key=key)
    rows = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//BosoGo//Availability//EN", "CALSCALE:GREGORIAN"]
    for start, end, kind, pk, changed, sequence in sorted(busy_intervals(cottage, timezone.localdate())):
        uid = salted_hmac("bookings.calendar-event", f"{cottage.pk}:{kind}:{pk}", algorithm="sha256").hexdigest()[:40]
        rows.extend([
            "BEGIN:VEVENT", f"UID:{uid}@bosogo.invalid", f"DTSTAMP:{changed.astimezone(UTC):%Y%m%dT%H%M%SZ}",
            f"DTSTART;VALUE=DATE:{start:%Y%m%d}", f"DTEND;VALUE=DATE:{end:%Y%m%d}", f"SEQUENCE:{sequence}",
            "SUMMARY:Busy", "CLASS:PRIVATE", "TRANSP:OPAQUE", "END:VEVENT",
        ])
    rows.extend(["END:VCALENDAR", ""])
    return HttpResponse("\r\n".join(rows), content_type="text/calendar; charset=utf-8", headers={
        "Content-Disposition": 'inline; filename="availability.ics"',
        "X-Robots-Tag": "noindex, nofollow",
        "Referrer-Policy": "no-referrer",
    })
