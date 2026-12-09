from datetime import timedelta

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import OuterRef, Prefetch, Subquery
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from .dashboard import owned_cottages
from .models import Booking, IncidentImpact, Promise, RecoveryOffer
from .promise_views import resource_scope
from .promises import local_time
from .readiness import assess, latest_cottage_incident, preparation, with_latest_evidence
from .recovery_offers import available_offers
from .resource_incidents import active_impacts, owner_incidents


@never_cache
@login_required
@require_safe
def attention(request):
    resource_scope(request.user)
    now = timezone.now()
    today = timezone.localdate(now)
    tomorrow = today + timedelta(days=1)
    cottages = owned_cottages(request.user)
    include_demo = request.GET.get("demo") == "1"
    if not include_demo:
        cottages = cottages.filter(is_demo=False)
    bookings = Booking.objects.filter(cottage__in=cottages, status=Booking.Status.CONFIRMED)
    arrival_checks = with_latest_evidence(Promise.objects.filter(
        required=True, kind__in=(Promise.Kind.ACCESS, Promise.Kind.CLEANLINESS),
    ).order_by("kind"))
    arrivals = bookings.filter(
        check_in__range=(today, tomorrow),
    ).select_related("cottage__resource").prefetch_related(
        Prefetch("promises", queryset=arrival_checks, to_attr="arrival_checks"),
    ).order_by("check_in", "cottage__name", "pk")
    page = Paginator(arrivals, 10).get_page(request.GET.get("page"))
    arrival_rows = []
    for booking in page.object_list:
        checks = []
        if booking.arrival_checks:
            plan = preparation(booking, now)
            changed_at = latest_cottage_incident(booking)
            for promise in booking.arrival_checks:
                promise.booking = booking
                state, reason, _ = assess(promise, plan, changed_at, now)
                checks.append((promise.get_kind_display(), state, reason))
        arrival_rows.append((booking, checks))

    upcoming_impacts = active_impacts(IncidentImpact.objects.filter(
        incident_id=OuterRef("pk"),
        reservation__booking__in=bookings, reservation__end_at__gt=now,
        reservation__start_at__lt=local_time(tomorrow + timedelta(days=1)),
    )).order_by("reservation__start_at", "pk").values("reservation__start_at")[:1]
    incidents = owner_incidents(request.user.pk).filter(resolved_at__isnull=True).select_related("resource").annotate(
        next_slot=Subquery(upcoming_impacts),
    ).filter(next_slot__isnull=False).order_by("next_slot", "pk")
    offers = available_offers(
        RecoveryOffer.objects.filter(
            original__booking__in=bookings, incident__in=owner_incidents(request.user.pk),
            accepted_at__isnull=False,
        ), now,
    ).select_related("original__booking__cottage", "target").order_by("expires_at", "pk")
    incident_rows = list(incidents[:11])
    offer_rows = list(offers[:11])
    return render(request, "bookings/owner_attention.html", {
        "arrival_rows": arrival_rows, "page": page, "include_demo": include_demo,
        "incidents": incident_rows[:10], "offers": offer_rows[:10],
        "more_incidents": len(incident_rows) > 10, "more_offers": len(offer_rows) > 10,
    })
