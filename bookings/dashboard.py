import uuid
from datetime import date, timedelta
from itertools import chain

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Exists, F, Func, OuterRef, Q, Subquery, Sum, Value
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe
from django.utils.translation import get_language, gettext_lazy as _

from .availability import busy_nights, busy_nights_by_cottage
from .exports import (
    BOOKING_COLUMNS, DEPOSIT_COLUMNS, PAYMENT_COLUMNS, booking_rows, csv_response, deposit_rows,
    payment_rows, report_rows,
)
from .forms import (
    BookingPaymentForm, BookingRefundForm, CottageBlockForm, CottageCleanerForm, CottageCreateForm,
    CottageSettingsForm, CottageWeatherForm, DateChangeForm, DepositMovementForm, LateTransferForm,
    ManualBookingForm, ReportPeriodForm, StorefrontBookingForm,
)
from .incidents import PHOTO_LINK_SALT, PHOTO_LINK_SECONDS
from .models import (
    Booking, BookingPayment, CleaningIncident, CleaningTask, Cottage, CottageBlock, CottageRateChange, LateTransfer,
    Membership, Organization, ProductEvent, Resource, ResourceReservation, TelegramInvite, TelegramNotice,
)
from .notifications import issue_invite, owner_notices, queue_status, requeue_notice, revoke_telegram_access
from .operations import cleaning_plans, upcoming_cleaning_tasks
from .passport import passport_link
from .promises import evaluate_booking_request
from .reporting import pilot_report
from .services import (
    BookingRejected,
    active_blocks,
    anonymize_booking_guest,
    block_dates,
    blocking_bookings,
    cancel_booking,
    confirm_prepayment,
    create_manual_booking,
    date_change_quote,
    date_change_snapshot,
    finish_cleaning_from_dashboard,
    managed_bookings,
    managed_cottages,
    management_memberships,
    record_booking_payment,
    record_checkout,
    record_deposit_movement,
    record_late_transfer,
    reopen_dates,
    reschedule_booking,
    resolve_late_transfer,
    start_cleaning_from_dashboard,
)

from .today import today_summary
from .weather import refresh_forecast, snapshot_for, upcoming_forecast


class PrepaymentForm(forms.Form):
    amount = forms.IntegerField(label=_("Получено, сом"), min_value=0, max_value=2**63 - 1)


def owner_memberships(user):
    return Membership.objects.filter(user=user, user__is_active=True, role=Membership.Role.OWNER)


@never_cache
@login_required
@require_safe
def home(request):
    if not management_memberships(request.user.pk).exists():
        raise Http404
    bookings = (
        managed_bookings(request.user.pk)
        .select_related("cottage", "cleaning_task")
        .order_by("-created_at", "-pk")
    )
    pending_cleaning = request.GET.get("cleaning") == "pending"
    show = "" if pending_cleaning else request.GET.get("show", "")
    upcoming, holds = show == "upcoming", show == "holds"
    summary = today_summary(bookings)
    if pending_cleaning:
        bookings = bookings.filter(cleaning_task__isnull=False, cleaning_task__done_at__isnull=True)
    elif upcoming:
        # Stays that have not ended yet and still count: confirmed ones and live reserves, soonest first.
        now = timezone.now()
        bookings = bookings.filter(check_out__gte=timezone.localdate()).filter(
            Q(status=Booking.Status.CONFIRMED) | Q(status=Booking.Status.HOLD, hold_expires_at__gt=now),
        ).order_by("check_in", "pk")
    elif holds:
        bookings = bookings.filter(status=Booking.Status.HOLD, hold_expires_at__gt=timezone.now()).order_by("hold_expires_at", "pk")
    query = request.GET.get("q", "").strip()[:100]
    if query:
        digits = "".join(ch for ch in query if ch.isdigit())
        match = Q(guest_name__icontains=query) | Q(cottage__name__icontains=query)
        if len(digits) >= 3:
            # Phones are stored as typed ("0700 123 456"), so compare digits only.
            bookings = bookings.annotate(phone_digits=Func(
                F("guest_phone"), Value(r"\D"), Value(""), Value("g"), function="regexp_replace",
            ))
            match |= Q(phone_digits__contains=digits)
        bookings = bookings.filter(match)
    page = Paginator(bookings, 20).get_page(request.GET.get("page"))
    is_owner = owner_memberships(request.user).exists()
    has_cottages = page.paginator.count > 0 or managed_cottages(request.user.pk).exists()
    return render(request, "bookings/owner_home.html", {
        "page": page, "pending_cleaning": pending_cleaning, "upcoming": upcoming, "holds": holds, "summary": summary, "query": query,
        "today": timezone.localdate(),
        "has_cottages": has_cottages, "can_add_cottage": is_owner,
    })


@never_cache
@login_required
@require_safe
def tasks(request):
    if not management_memberships(request.user.pk).exists():
        raise Http404
    completed = request.GET.get("status") == "completed"
    now = timezone.now()
    scope = CleaningTask.objects.filter(
        booking__in=managed_bookings(request.user.pk),
    ).select_related("booking__cottage", "cleaner__user")
    if completed:
        listing = scope.filter(done_at__isnull=False).order_by("-done_at", "-pk")
    else:
        listing = upcoming_cleaning_tasks(scope, now)
    page = Paginator(listing, 20).get_page(request.GET.get("page"))
    rows = list(page)
    plans = {} if completed else cleaning_plans(rows, now)
    return render(request, "bookings/owner_tasks.html", {
        "page": page,
        "completed": completed,
        "rows": [(task, plans.get(task.pk)) for task in rows],
    })


def owned_organizations(user):
    return Organization.objects.filter(
        pk__in=owner_memberships(user).values("organization_id"),
    ).order_by("name", "pk")


def owned_cottages(user):
    return Cottage.objects.filter(
        organization_id__in=owner_memberships(user).values("organization_id"),
    )


@never_cache
@login_required
@require_safe
def subscriptions(request):
    organizations = list(owned_organizations(request.user).select_related("subscription"))
    if not organizations:
        raise Http404
    today = timezone.localdate()
    rows = []
    for organization in organizations:
        subscription = getattr(organization, "subscription", None)
        status = subscription.status_on(today) if subscription else None
        paused = bool(subscription and subscription.public_reservations_paused(today))
        rows.append((organization, subscription, status, paused))
    return render(request, "bookings/owner_subscriptions.html", {"rows": rows})


@never_cache
@login_required
@require_safe
def subscription_payments(request, organization_id):
    if not 0 < organization_id <= 2**63 - 1:
        raise Http404
    organization = get_object_or_404(owned_organizations(request.user).select_related("subscription"), pk=organization_id)
    subscription = getattr(organization, "subscription", None)
    if subscription is None:
        raise Http404
    rows = subscription.payments.order_by("-confirmed_at", "-pk")
    return render(request, "bookings/owner_subscription_payments.html", {
        "organization": organization, "page": Paginator(rows, 20).get_page(request.GET.get("page")),
    })


@never_cache
@login_required
@require_safe
def owner_exports(request):
    organizations = owned_organizations(request.user)
    if not organizations.exists():
        raise Http404
    return render(request, "bookings/owner_exports.html", {"organizations": organizations})


@never_cache
@login_required
@require_safe
def download_owner_export(request, organization_id, report):
    if not 0 < organization_id <= 2**63 - 1:
        raise Http404
    organization = get_object_or_404(owner_memberships(request.user), organization_id=organization_id)
    bookings = Booking.objects.filter(cottage__organization_id=organization.organization_id)
    if report == "bookings":
        return csv_response(f"bosogo-{organization_id}-bookings.csv", BOOKING_COLUMNS, booking_rows(bookings))
    if report == "payments":
        return csv_response(f"bosogo-{organization_id}-payments.csv", PAYMENT_COLUMNS, payment_rows(bookings))
    if report == "deposits":
        return csv_response(f"bosogo-{organization_id}-deposits.csv", DEPOSIT_COLUMNS, deposit_rows(bookings))
    raise Http404


@never_cache
@login_required
@require_safe
def owner_setup(request):
    if not owner_memberships(request.user).exists():
        raise Http404
    first_confirmation = ProductEvent.objects.filter(
        booking__cottage_id=OuterRef("pk"),
        name=ProductEvent.Name.BOOKING_CONFIRMED,
        booking__productevent__name=ProductEvent.Name.HOLD_CREATED,
    ).order_by("occurred_at", "pk").values("booking__reference")[:1]
    cottages = owned_cottages(request.user).select_related("organization").annotate(
        first_storefront_booking=Subquery(first_confirmation),
    ).order_by("organization__name", "name", "pk")
    return render(request, "bookings/owner_setup.html", {
        "rows": [
            (cottage, request.build_absolute_uri(reverse("storefront", args=[cottage.slug])) if cottage.is_published else "")
            for cottage in cottages
        ],
        "support_email": settings.BOSOGO_SUPPORT_EMAIL,
        "tagged_sources": StorefrontBookingForm.tagged_sources,
    })


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def add_cottage(request):
    organizations = owned_organizations(request.user)
    organization_ids = list(organizations.values_list("pk", flat=True)[:2])
    if not organization_ids:
        raise Http404
    form = CottageCreateForm(
        request.POST if request.method == "POST" else None,
        organizations=organizations,
        initial={
            "request_key": uuid.uuid4(),
            "organization": organization_ids[0] if len(organization_ids) == 1 else None,
        },
        label_suffix="",
    )
    status = 200
    if request.method == "POST":
        status = 400
        if form.is_valid():
            fields = form.cleaned_data.copy()
            request_key = fields.pop("request_key")
            organization = fields.pop("organization")
            with transaction.atomic():
                get_object_or_404(
                    owner_memberships(request.user).select_for_update(of=("self",)),
                    organization=organization,
                )
                cottage, created = Cottage.objects.get_or_create(
                    slug=f"cottage-{request_key.hex}",
                    defaults={"organization": organization, **fields},
                )
            if cottage.organization_id != organization.pk or any(
                getattr(cottage, name) != value for name, value in fields.items()
            ):
                form.add_error(None, _("Эта форма уже использована. Откройте новую форму для другого объекта."))
                status = 409
            else:
                if created:
                    messages.success(request, _("Объект добавлен. Перед публикацией внесите занятые даты."))
                return redirect("owner_setup")
    return render(request, "bookings/owner_add_cottage.html", {"form": form}, status=status)


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def cottage_settings(request, cottage_id):
    if not 0 < cottage_id <= 2**63 - 1:
        raise Http404
    cottages = owned_cottages(request.user)
    if request.method == "POST":
        with transaction.atomic():
            cottage = get_object_or_404(cottages.select_for_update(), pk=cottage_id)
            previous_prices = (cottage.weekday_price, cottage.weekend_price)
            form = CottageSettingsForm(request.POST, instance=cottage, label_suffix="")
            if form.is_valid():
                form.save()
                if previous_prices != (cottage.weekday_price, cottage.weekend_price):
                    CottageRateChange.from_cottage(cottage, request.user, previous_prices).save()
                messages.success(request, _("Тариф и видимость витрины сохранены."))
                return redirect("owner_setup")
        status = 400
    else:
        cottage = get_object_or_404(cottages, pk=cottage_id)
        form = CottageSettingsForm(instance=cottage, label_suffix="")
        status = 200
    return render(request, "bookings/owner_cottage_settings.html", {
        "cottage": cottage, "form": form,
    }, status=status)


@never_cache
@login_required
@require_safe
def cottage_rate_history(request, cottage_id):
    if not 0 < cottage_id <= 2**63 - 1:
        raise Http404
    cottage = get_object_or_404(owned_cottages(request.user), pk=cottage_id)
    changes = cottage.rate_changes.select_related("actor").order_by("-created_at", "-pk")
    page = Paginator(changes, 20).get_page(request.GET.get("page"))
    return render(request, "bookings/owner_cottage_rate_history.html", {"cottage": cottage, "page": page})


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def cottage_cleaner_settings(request, cottage_id):
    if not 0 < cottage_id <= 2**63 - 1:
        raise Http404
    cottages = owned_cottages(request.user)
    status = 200
    if request.method == "POST":
        with transaction.atomic():
            cottage = get_object_or_404(cottages.select_for_update(of=("self",)), pk=cottage_id)
            get_object_or_404(
                owner_memberships(request.user).select_for_update(of=("self",)),
                organization_id=cottage.organization_id,
            )
            form = CottageCleanerForm(request.POST, cottage=cottage, label_suffix="")
            status = 400
            if form.is_valid():
                cleaner = form.cleaned_data["cleaner"]
                candidates = form.fields["cleaner"].queryset
                if cleaner and not candidates.select_for_update(of=("self",)).filter(pk=cleaner.pk).exists():
                    form.add_error("cleaner", _("Этот смотритель больше недоступен."))
                    status = 409
                else:
                    if cottage.cleaner_id != (cleaner.pk if cleaner else None):
                        cottage.cleaner = cleaner
                        cottage.save(update_fields=["cleaner"])
                    messages.success(request, _("Смотритель для следующих выездов сохранён."))
                    return redirect("owner_cottage_cleaner_settings", cottage_id=cottage.pk)
    else:
        cottage = get_object_or_404(cottages, pk=cottage_id)
        form = CottageCleanerForm(cottage=cottage, label_suffix="")
    return render(request, "bookings/owner_cottage_cleaner.html", {"cottage": cottage, "form": form}, status=status)


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def cottage_weather(request, cottage_id):
    if not 0 < cottage_id <= 2**63 - 1:
        raise Http404
    cottage = get_object_or_404(owned_cottages(request.user), pk=cottage_id)
    if request.method == "POST" and request.POST.get("action") == "refresh":
        outcome = refresh_forecast(cottage)
        if outcome == "unavailable":
            messages.warning(request, _("Источник временно недоступен. Прогноз не обновился."))
        elif outcome == "updated":
            messages.success(request, _("Прогноз проверен у источника."))
        elif outcome == "cached":
            messages.info(request, _("Следующее обновление доступно после указанного времени."))
        else:
            messages.info(request, _("Для обновления нужны обе координаты и контакт интеграции."))
        return redirect("owner_cottage_weather", cottage_id=cottage.pk)

    form = CottageWeatherForm(request.POST if request.method == "POST" else None, instance=cottage, label_suffix="")
    status = 200
    if request.method == "POST":
        if form.is_valid():
            # Coordinate edits must not overwrite a concurrently changed tariff or publication state.
            owned_cottages(request.user).filter(pk=cottage.pk).update(
                weather_latitude=form.cleaned_data["weather_latitude"],
                weather_longitude=form.cleaned_data["weather_longitude"],
            )
            messages.success(request, _("Координаты сохранены."))
            return redirect("owner_cottage_weather", cottage_id=cottage.pk)
        status = 400
    snapshot = snapshot_for(cottage) if status == 200 and cottage.weather_latitude is not None else None
    now = timezone.now()
    return render(request, "bookings/owner_cottage_weather.html", {
        "cottage": cottage, "form": form,
        "configured": bool(settings.BOSOGO_WEATHER_CONTACT_EMAIL),
        "has_coordinates": status == 200 and cottage.weather_latitude is not None and cottage.weather_longitude is not None,
        "snapshot": snapshot, "forecast": upcoming_forecast(snapshot, now), "now": now,
        "old_forecast": bool(snapshot and snapshot.source_updated_at and snapshot.source_updated_at < now - timedelta(hours=12)),
    }, status=status)


def calendar_lane(cells, days, start, end):
    """Merge the nights one stay or block covers into a single bar for the calendar row."""
    lane = []
    for day, occupancy in zip(days, cells):
        if occupancy is not None and lane and lane[-1]["occupancy"] is occupancy:
            lane[-1]["span"] += 1
            continue
        lane.append({
            "occupancy": occupancy, "day": day, "span": 1,
            "cut_start": occupancy is not None and occupancy.check_in < start,
        })
    for segment in lane:
        occupancy = segment["occupancy"]
        segment["cut_end"] = occupancy is not None and occupancy.check_out > end
        if occupancy is not None:
            segment["nights"] = (occupancy.check_out - occupancy.check_in).days
    return lane


CALENDAR_VIEWS = ("weeks", "month", "year")


def month_start(day):
    return day.replace(day=1)


def add_months(day, count):
    """The first day of the month count months after day's month."""
    index = day.year * 12 + day.month - 1 + count
    return date(index // 12, index % 12 + 1, 1)


def calendar_occupancy(cottages, cottage_ids, start, end, now):
    """(cottage_id, night) -> the confirmed stay, live hold or owner block that takes that night."""
    occupied = {}
    bookings = blocking_bookings(
        Booking.objects.filter(cottage__in=cottages, cottage_id__in=cottage_ids),
        check_in=start, check_out=end, now=now,
    ).only("cottage", "check_in", "check_out", "reference", "guest_name", "status").order_by("status", "pk")
    blocks = active_blocks(
        CottageBlock.objects.filter(cottage__in=cottages, cottage_id__in=cottage_ids),
        check_in=start, check_out=end,
    ).only("cottage", "check_in", "check_out", "reason")
    for occupancy in chain(bookings, blocks):
        first = max(start, occupancy.check_in)
        nights = (min(end, occupancy.check_out) - first).days
        for offset in range(nights):
            occupied.setdefault((occupancy.cottage_id, first + timedelta(days=offset)), occupancy)
    return occupied


def year_overview(visible_cottages, occupied, first_month, today):
    """Per cottage, twelve months: how many nights are taken, by what, and a tick per night."""
    rows = []
    for cottage in visible_cottages:
        months = []
        for index in range(12):
            month = add_months(first_month, index)
            following = add_months(month, 1)
            ticks, stays, taken = [], set(), 0
            day = month
            while day < following:
                occupancy = occupied.get((cottage.pk, day))
                if occupancy is None:
                    kind = "past" if day < today else "free"
                elif getattr(occupancy, "reason", None):
                    kind = "closed"
                else:
                    kind = occupancy.status
                    stays.add(occupancy.pk)
                if occupancy is not None:
                    taken += 1
                ticks.append(kind)
                day += timedelta(days=1)
            nights = (following - month).days
            months.append({
                "month": month, "ticks": ticks, "taken": taken, "nights": nights,
                "offset": range(month.weekday()),
                "stays": len(stays), "percent": round(taken * 100 / nights),
            })
        rows.append((cottage, months))
    return rows


def forward_load(cottages, today, now, months=12):
    """Bookings ahead: per month, how many nights are confirmed, held or closed, and what is already sold."""
    cottage_ids = list(cottages.values_list("pk", flat=True))
    first = month_start(today)
    end = add_months(first, months)
    occupied = calendar_occupancy(cottages, cottage_ids, today, end, now)
    rows = []
    for index in range(months):
        month = add_months(first, index)
        following = add_months(month, 1)
        days = max(0, (following - max(month, today)).days)
        counts = {"confirmed": 0, "hold": 0, "closed": 0}
        for (cottage_id, night), occupancy in occupied.items():
            if month <= night < following:
                kind = "closed" if getattr(occupancy, "reason", None) else occupancy.status
                if kind in counts:
                    counts[kind] += 1
        open_nights = days * len(cottage_ids) - counts["closed"]
        rows.append({
            "month": month, "open": open_nights, **counts,
            "percent": round(counts["confirmed"] * 100 / open_nights) if open_nights > 0 else 0,
            "hold_percent": round(counts["hold"] * 100 / open_nights) if open_nights > 0 else 0,
        })
    sold = Booking.objects.filter(
        cottage_id__in=cottage_ids, status=Booking.Status.CONFIRMED, check_out__gt=today, check_in__lt=end,
    ).aggregate(total=Sum("total_price"), count=Count("pk"))
    return {
        "rows": rows,
        "nights": sum(row["confirmed"] for row in rows),
        "revenue": sold["total"] or 0,
        "stays": sold["count"],
    }


def booking_timeline(booking, cleaning, payments, date_changes, now):
    """Everything that happened to one booking, oldest first, for the «История брони» list."""
    events = [{"at": booking.created_at, "kind": "created"}]
    names = dict(ProductEvent.objects.filter(booking=booking).values_list("name", "occurred_at"))
    for name, kind in (
        (ProductEvent.Name.BOOKING_CONFIRMED, "confirmed"),
        (ProductEvent.Name.CHECKOUT_RECORDED, "checkout"),
        (ProductEvent.Name.BOOKING_CANCELLED, "cancelled"),
    ):
        if name in names:
            events.append({"at": names[name], "kind": kind})
    if booking.status == Booking.Status.CONFIRMED and "confirmed" not in {e["kind"] for e in events} and booking.prepaid_at:
        events.append({"at": booking.prepaid_at, "kind": "confirmed"})
    if booking.status == Booking.Status.HOLD and booking.hold_expires_at <= now:
        events.append({"at": booking.hold_expires_at, "kind": "expired"})
    events += [{"at": payment.recorded_at, "kind": payment.kind, "item": payment} for payment in payments]
    events += [{"at": change.changed_at, "kind": "moved", "item": change} for change in date_changes]
    if cleaning:
        if cleaning.started_at:
            events.append({"at": cleaning.started_at, "kind": "cleaning_started", "item": cleaning})
        if cleaning.done_at:
            events.append({"at": cleaning.done_at, "kind": "cleaning_done", "item": cleaning})
    if booking.guest_anonymized_at:
        events.append({"at": booking.guest_anonymized_at, "kind": "anonymized"})
    return sorted((event for event in events if event["at"]), key=lambda event: event["at"])


@never_cache
@login_required
@require_safe
def calendar(request):
    if not management_memberships(request.user.pk).exists():
        raise Http404
    view = request.GET.get("view", "weeks")
    if view not in CALENDAR_VIEWS:
        view = "weeks"
    now = timezone.now()
    today = timezone.localdate(now)
    try:
        start = date.fromisoformat(request.GET.get("start", today.isoformat()))
    except ValueError:
        start = today
    start = max(date(2000, 1, 1), min(start, date(2100, 1, 1)))
    if view == "weeks":
        window = timedelta(days=14)
        end = start + window
        previous_date, next_date = start - window, end
    else:
        start = month_start(start)
        end = add_months(start, 12 if view == "year" else 1)
        step = 12 if view == "year" else 1
        previous_date, next_date = add_months(start, -step), add_months(start, step)
    cottages = managed_cottages(request.user.pk)
    cottage_page = Paginator(cottages.only("name").order_by("name", "pk"), 20).get_page(request.GET.get("page"))
    visible_cottages = list(cottage_page)
    cottage_ids = [cottage.pk for cottage in visible_cottages]
    occupied = calendar_occupancy(cottages, cottage_ids, start, end, now)
    context = {
        "view": view,
        "today": today,
        "start": start,
        "end_day": end - timedelta(days=1),
        "cottage_page": cottage_page,
        "has_cottages": bool(visible_cottages),
        "previous_date": previous_date,
        "next_date": next_date,
        "month_choices": [add_months(month_start(today), offset) for offset in range(-3, 25)],
        "this_month": month_start(today),
    }
    if view == "year":
        rows = year_overview(visible_cottages, occupied, start, today)
        # One cottage at a time; the others stay one click away in the list beside it.
        chosen = requested_cottage_id(request, cottages)
        context["year_rows"] = rows
        context["year_objects"] = [
            (cottage, round(sum(m["taken"] for m in months) * 100 / sum(m["nights"] for m in months)))
            for cottage, months in rows
        ]
        context["year_selected"] = next((row for row in rows if row[0].pk == chosen), rows[0] if rows else None)
        context["year_months"] = [add_months(start, index) for index in range(12)]
    else:
        days = [start + timedelta(days=offset) for offset in range((end - start).days)]
        rows = [(cottage, [occupied.get((cottage.pk, day)) for day in days]) for cottage in visible_cottages]
        context.update({
            "days": days,
            "rows": rows,
            "lanes": [(cottage, calendar_lane(cells, days, start, end)) for cottage, cells in rows],
        })
    return render(request, "bookings/owner_calendar.html", context)


def requested_cottage_id(request, cottages):
    value = request.GET.get("cottage", "")
    if value.isascii() and value.isdecimal() and len(value) <= 19:
        cottage_id = int(value)
        if 0 < cottage_id <= 2**63 - 1:
            return cottages.filter(pk=cottage_id).values_list("pk", flat=True).first()
    return None


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def calendar_blocks(request):
    if not management_memberships(request.user.pk).exists():
        raise Http404
    cottages = managed_cottages(request.user.pk)
    today = timezone.localdate()
    form = CottageBlockForm(
        request.POST if request.method == "POST" else None, cottages=cottages, label_suffix="",
        initial={"cottage": requested_cottage_id(request, cottages)} if request.method != "POST" else None,
    )
    form.fields["check_in"].widget.attrs["min"] = today.isoformat()
    form.fields["check_out"].widget.attrs["min"] = (today + timedelta(days=1)).isoformat()
    status = 200
    if request.method == "POST":
        if form.is_valid():
            try:
                block_dates(request.user.pk, **form.cleaned_data)
            except Cottage.DoesNotExist as error:
                raise Http404 from error
            except BookingRejected as error:
                form.add_error(None, str(error))
                status = 409
            else:
                messages.success(request, _("Период закрыт для бронирования."))
                return redirect("owner_calendar_blocks")
        else:
            status = 400
    blocks = CottageBlock.objects.filter(
        cottage__in=cottages, check_out__gt=today, reopened_at__isnull=True,
    ).select_related("cottage").order_by("check_in", "pk")
    return render(request, "bookings/owner_calendar_blocks.html", {
        "form": form, "blocks": Paginator(blocks, 20).get_page(request.GET.get("page")),
        "availability": busy_nights_by_cottage(cottages, today),
    }, status=status)


@never_cache
@login_required
@require_POST
def reopen_calendar_block(request, block_id):
    if not 0 < block_id <= 2**63 - 1:
        raise Http404
    try:
        reopen_dates(request.user.pk, block_id)
    except (Cottage.DoesNotExist, CottageBlock.DoesNotExist) as error:
        raise Http404 from error
    messages.success(request, _("Период снова доступен для бронирования."))
    return redirect("owner_calendar_blocks")


@never_cache
@login_required
@require_safe
def statistics(request):
    if not management_memberships(request.user.pk).exists():
        raise Http404
    include_demo = request.GET.get("demo") == "1"
    cottages = managed_cottages(request.user.pk)
    if not include_demo:
        cottages = cottages.filter(is_demo=False)
    form = ReportPeriodForm(request.GET, label_suffix="")
    presets = report_presets(form)
    context = {
        "include_demo": include_demo, "period_form": form, "presets": presets,
        "custom_period": form.is_valid() and form.cleaned_data.get("date_from") is not None
        and not any(preset["current"] for preset in presets),
    }
    if not form.is_valid():
        return render(request, "bookings/owner_statistics.html", context, status=400)
    owners = owner_memberships(request.user)
    reliability_cottages = None
    if settings.BOSOGO_PROMISE_ENGINE_ENABLED and owners.exists():
        reliability_cottages = cottages.filter(organization_id__in=owners.values("organization_id"))
    report = pilot_report(cottages, reliability_cottages=reliability_cottages, **form.cleaned_data)
    if request.GET.get("format") == "csv":
        return csv_response(
            "bosogo-owner-report.csv",
            (_("Раздел"), _("Показатель"), _("Значение")),
            report_rows(report, include_demo),
        )
    now = timezone.now()
    ahead = forward_load(cottages, timezone.localdate(now), now)
    return render(request, "bookings/owner_statistics.html", {**context, **report, "ahead": ahead})


def report_presets(form):
    """Ready-made report periods shown as buttons above the custom date fields."""
    today = timezone.localdate()
    month_start = today.replace(day=1)
    last_month_end = month_start - timedelta(days=1)
    presets = [
        (_("7 дней"), today - timedelta(days=6), today),
        (_("30 дней"), None, None),
        (_("90 дней"), today - timedelta(days=89), today),
        (_("Этот месяц"), month_start, today),
        (_("Прошлый месяц"), last_month_end.replace(day=1), last_month_end),
    ]
    chosen = (form.cleaned_data.get("date_from"), form.cleaned_data.get("date_to")) if form.is_valid() else ("?", "?")
    return [
        {"label": label, "start": start, "end": end, "current": (start, end) == chosen}
        for label, start, end in presets
    ]


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def add_booking(request):
    if not management_memberships(request.user.pk).exists():
        raise Http404
    today = timezone.localdate()
    resources = None
    if settings.BOSOGO_PROMISE_ENGINE_ENABLED:
        resources = Resource.objects.filter(
            organization_id__in=management_memberships(request.user.pk).values("organization_id"),
            is_active=True, kind__in=(Resource.Kind.SAUNA, Resource.Kind.TRANSPORT),
        )
    cottages = managed_cottages(request.user.pk)
    initial = {"request_key": uuid.uuid4()}
    if request.method != "POST":
        if not cottages.exists():
            if owner_memberships(request.user).exists():
                return redirect("owner_add_cottage")
            return redirect("owner_home")
        initial["cottage"] = requested_cottage_id(request, cottages)
        try:
            requested_day = date.fromisoformat(request.GET.get("check_in", ""))
        except ValueError:
            requested_day = None
        if requested_day and today <= requested_day < date.max:
            initial["check_in"] = requested_day
            initial["check_out"] = requested_day + timedelta(days=1)
    form = ManualBookingForm(
        request.POST if request.method == "POST" else None,
        cottages=cottages, initial=initial,
        label_suffix="",
        resources=resources,
    )
    form.fields["check_in"].widget.attrs["min"] = today.isoformat()
    form.fields["check_out"].widget.attrs["min"] = (today + timedelta(days=1)).isoformat()
    status = 200
    result = None
    if request.method == "POST":
        if form.is_valid():
            draft = request.POST.get("action")
            if draft == "evaluate" and settings.BOSOGO_PROMISE_ENGINE_ENABLED:
                data = form.cleaned_data
                result = evaluate_booking_request(
                    cottage=data["cottage"], check_in=data["check_in"], check_out=data["check_out"],
                    guest_count=data.get("guest_count"), services=data["services"],
                    cleaning_start=data.get("cleaning_start"),
                )
                return render(request, "bookings/owner_add_booking.html", {
                    "form": form, "result": result, "promise_enabled": True,
                    "availability": busy_nights_by_cottage(cottages, today),
                })
            try:
                booking = create_manual_booking(
                    request.user.pk, hold=draft == "hold" and settings.BOSOGO_PROMISE_ENGINE_ENABLED,
                    **form.cleaned_data,
                )
            except Cottage.DoesNotExist as error:
                raise Http404 from error
            except BookingRejected as error:
                form.add_error(None, str(error))
                status = 409
            else:
                messages.success(request, _("Резерв создан на 30 минут.") if booking.status == Booking.Status.HOLD
                                 else _("Бронь сохранена. Даты заняты."))
                return redirect("owner_booking", reference=booking.reference)
        else:
            status = 400
    return render(request, "bookings/owner_add_booking.html", {
        "form": form, "promise_enabled": settings.BOSOGO_PROMISE_ENGINE_ENABLED,
        "availability": busy_nights_by_cottage(cottages, today),
    }, status=status)


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def booking_detail(request, reference):
    booking = get_object_or_404(
        managed_bookings(request.user.pk).select_related("cottage", "cleaning_task__cleaner"),
        reference=reference,
    )
    form = PrepaymentForm(
        request.POST if request.method == "POST" else None,
        label_suffix="",
    )
    status = 200
    if request.method == "POST":
        if form.is_valid():
            try:
                confirm_prepayment(request.user.pk, reference, form.cleaned_data["amount"])
            except Booking.DoesNotExist as error:
                raise Http404 from error
            except BookingRejected as error:
                form.add_error(None, str(error))
                status = 409
            else:
                messages.success(request, _("Предоплата отмечена. Бронь подтверждена."))
                return redirect("owner_booking", reference=reference)
        else:
            status = 400

    cleaning = getattr(booking, "cleaning_task", None)
    notice = None
    if cleaning and cleaning.cleaner_id:
        notice = TelegramNotice.objects.filter(
            booking=booking, recipient_id=cleaning.cleaner_id,
            kind=TelegramNotice.Kind.CLEANING_CREATED,
        ).first()

    amount_paid = booking.amount_paid
    payments = list(booking.payments.select_related("recorded_by").order_by("-recorded_at", "-pk"))
    date_changes = list(booking.date_changes.select_related("changed_by").order_by("-changed_at", "-pk"))
    return render(
        request,
        "bookings/owner_booking.html",
        {
            "booking": booking,
            "form": form,
            "guest_passport": passport_link(request, booking),
            "show_anonymization": booking.can_anonymize_guest and owner_memberships(request.user).filter(
                organization_id=booking.cottage.organization_id,
            ).exists(),
            "cleaning": cleaning,
            "incident_history": [
                (incident, signing.dumps([incident.pk, request.user.pk], salt=PHOTO_LINK_SALT))
                for incident in cleaning.incidents.defer("photo")
                .select_related("cleaner__user").order_by("-created_at", "-pk")
            ] if cleaning else [],
            "notice": notice,
            "can_manage_cottage_telegram": owner_memberships(request.user).filter(
                organization_id=booking.cottage.organization_id,
            ).exists() if cleaning and cleaning.cleaner_id else False,
            "today": timezone.localdate(),
            "amount_paid": amount_paid,
            "amount_due": booking.total_price - amount_paid,
            "deposit_balance": booking.deposit_balance,
            "deposit_movements": booking.deposit_movements.select_related("recorded_by").order_by("-recorded_at", "-pk"),
            "payments": payments,
            "promise_enabled": settings.BOSOGO_PROMISE_ENGINE_ENABLED,
            "date_changes": date_changes,
            "timeline": booking_timeline(booking, cleaning, payments, date_changes, timezone.now()),
        },
        status=status,
    )


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def anonymize_guest(request, reference):
    booking = get_object_or_404(
        Booking.objects.filter(cottage__in=owned_cottages(request.user)), reference=reference,
    )
    status = 200
    error_message = ""
    if request.method == "POST":
        if request.POST.get("confirmed") != "yes":
            error_message = _("Подтвердите удаление контактов.")
            status = 400
        else:
            try:
                anonymize_booking_guest(request.user.pk, reference)
            except Booking.DoesNotExist as error:
                raise Http404 from error
            except BookingRejected as error:
                error_message = str(error)
                status = 409
            else:
                messages.success(request, _("Имя и телефон удалены из брони."))
                return redirect("owner_booking", reference=reference)
    return render(request, "bookings/owner_anonymize_guest.html", {
        "booking": booking, "error_message": error_message,
    }, status=status)


@never_cache
@login_required
@require_safe
def incident_photo(request, token):
    try:
        incident_id, user_id = signing.loads(token, salt=PHOTO_LINK_SALT, max_age=PHOTO_LINK_SECONDS)
    except signing.BadSignature as error:
        raise Http404 from error
    if user_id != request.user.pk:
        raise Http404
    incident = get_object_or_404(
        CleaningIncident.objects.filter(task__booking__in=managed_bookings(request.user.pk)).only("photo"),
        pk=incident_id,
    )
    response = HttpResponse(bytes(incident.photo), content_type="image/jpeg")
    response.headers["Content-Disposition"] = 'inline; filename="incident.jpg"'
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def add_payment(request, reference, refund=False):
    booking = get_object_or_404(
        managed_bookings(request.user.pk).select_related("cottage"), reference=reference,
    )
    limit = booking.amount_paid if refund else booking.amount_due
    kind = BookingPayment.Kind.REFUND if refund else BookingPayment.Kind.SUPPLEMENT
    form_class = BookingRefundForm if refund else BookingPaymentForm
    form = form_class(
        request.POST if request.method == "POST" else None,
        initial={"request_key": uuid.uuid4()}, label_suffix="",
    )
    status = 200
    if request.method == "POST":
        if form.is_valid():
            try:
                record_booking_payment(request.user.pk, reference, kind=kind, **form.cleaned_data)
            except Booking.DoesNotExist as error:
                raise Http404 from error
            except BookingRejected as error:
                form.add_error(None, str(error))
                booking.refresh_from_db()
                limit = booking.amount_paid if refund else booking.amount_due
                status = 409
            else:
                messages.success(request, _("Возврат записан.") if refund else _("Доплата сохранена."))
                return redirect("owner_booking", reference=reference)
        else:
            status = 400
    statuses = (Booking.Status.CONFIRMED, Booking.Status.COMPLETED)
    if refund:
        statuses += (Booking.Status.CANCELLED,)
    return render(request, "bookings/owner_add_payment.html", {
        "booking": booking, "form": form, "limit": limit, "refund": refund,
        "eligible": booking.status in statuses and limit > 0,
    }, status=status)


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def add_deposit_movement(request, reference):
    booking = get_object_or_404(
        managed_bookings(request.user.pk).select_related("cottage"), reference=reference,
    )
    form = DepositMovementForm(
        request.POST if request.method == "POST" else None,
        initial={"request_key": uuid.uuid4()}, label_suffix="",
    )
    status = 200
    if request.method == "POST":
        status = 400
        if form.is_valid():
            try:
                record_deposit_movement(request.user.pk, reference, **form.cleaned_data)
            except Booking.DoesNotExist as error:
                raise Http404 from error
            except BookingRejected as error:
                form.add_error(None, str(error))
                status = 409
            else:
                messages.success(request, _("Операция по залогу сохранена."))
                return redirect("owner_booking", reference=reference)
    balance = booking.deposit_balance
    return render(request, "bookings/owner_deposit_movement.html", {
        "booking": booking, "form": form, "deposit_balance": balance,
        "eligible": booking.status == Booking.Status.CONFIRMED or balance > 0,
    }, status=status)


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def late_transfer(request, reference):
    booking = get_object_or_404(
        managed_bookings(request.user.pk).select_related("cottage", "late_transfer__replacement"),
        reference=reference,
    )
    transfer = getattr(booking, "late_transfer", None)
    if transfer is None and not booking.hold_expired:
        raise Http404
    status = 200
    action = request.POST.get("action") if request.method == "POST" else None
    if request.method == "POST" and action not in ("record", "replace", "refund"):
        raise Http404
    refund = action == "refund"
    use_dates = action == "replace" or (transfer is not None and action != "record")
    form_class = DateChangeForm if use_dates else LateTransferForm
    if refund:
        form_class = forms.Form
    form = form_class(
        request.POST if request.method == "POST" else None,
        label_suffix="",
    )
    if request.method == "POST":
        if refund or form.is_valid():
            try:
                if refund:
                    resolve_late_transfer(request.user.pk, reference)
                elif action == "replace":
                    resolve_late_transfer(request.user.pk, reference, **form.cleaned_data)
                else:
                    record_late_transfer(request.user.pk, reference, **form.cleaned_data)
            except (Booking.DoesNotExist, LateTransfer.DoesNotExist) as error:
                raise Http404 from error
            except BookingRejected as error:
                form.add_error(None, str(error))
                status = 409
            else:
                return redirect("owner_late_transfer", reference=reference)
        else:
            status = 400
    return render(request, "bookings/owner_late_transfer.html", {
        "booking": booking, "transfer": transfer, "form": form,
        "has_add_ons": booking.resource_reservations.filter(status__in=(
            ResourceReservation.Status.HELD, ResourceReservation.Status.EXPIRED,
        )).exclude(resource__kind=Resource.Kind.COTTAGE).exists(),
    }, status=status)


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def change_dates(request, reference):
    booking = get_object_or_404(
        managed_bookings(request.user.pk).select_related("cottage"), reference=reference,
    )
    initial = {"check_in": booking.check_in, "check_out": booking.check_out}
    applying = request.method == "POST" and "quote" in request.POST
    form = DateChangeForm(
        request.POST if request.method == "POST" and not applying else None,
        initial=initial, label_suffix="",
    )
    quote = None
    total = None
    status = 200
    issue = None
    if applying:
        try:
            proposal = signing.loads(request.POST["quote"], salt="bosogo-change-dates", max_age=900)
            if proposal["reference"] != str(reference):
                raise signing.BadSignature
            reschedule_booking(
                request.user.pk, reference,
                check_in=date.fromisoformat(proposal["check_in"]),
                check_out=date.fromisoformat(proposal["check_out"]),
                old=proposal["old"], quoted_total=proposal["total"],
            )
        except Booking.DoesNotExist as error:
            raise Http404 from error
        except signing.BadSignature:
            issue = _("Подтверждение устарело. Проверьте даты ещё раз.")
            status = 409
        except BookingRejected as error:
            issue = str(error)
            status = 409
        else:
            messages.success(request, _("Даты брони обновлены."))
            return redirect("owner_booking", reference=reference)
    elif request.method == "POST":
        if form.is_valid():
            try:
                total = date_change_quote(booking, **form.cleaned_data)
            except BookingRejected as error:
                issue = str(error)
                status = 409
            else:
                quote = signing.dumps({
                    "reference": str(reference), "old": date_change_snapshot(booking), "total": total,
                    "check_in": form.cleaned_data["check_in"].isoformat(),
                    "check_out": form.cleaned_data["check_out"].isoformat(),
                }, salt="bosogo-change-dates")
        else:
            status = 400
    return render(request, "bookings/owner_change_dates.html", {
        "booking": booking, "form": form, "quote": quote,
        "total": total, "issue": issue,
        "availability": busy_nights(booking.cottage, timezone.localdate(), exclude_booking=booking.pk),
    }, status=status)


OWNER_ACTIONS = {
    "cancel": (cancel_booking, _("Бронь отменена. Даты снова доступны.")),
    "checkout": (record_checkout, _("Выезд оформлен. Задача на уборку создана.")),
    "start-cleaning": (start_cleaning_from_dashboard, _("Уборка начата.")),
    "cleaned": (finish_cleaning_from_dashboard, _("Уборка завершена.")),
}


@never_cache
@login_required
@require_POST
def booking_action(request, reference, action):
    if action not in OWNER_ACTIONS:
        raise Http404
    operation, success = OWNER_ACTIONS[action]
    try:
        operation(request.user.pk, reference)
    except (Booking.DoesNotExist, CleaningTask.DoesNotExist) as error:
        raise Http404 from error
    except BookingRejected as error:
        messages.error(request, str(error))
    else:
        messages.success(request, success)
    if request.POST.get("return_to") == "tasks" and action in ("start-cleaning", "cleaned"):
        return redirect("owner_tasks")
    return redirect("owner_booking", reference=reference)


@never_cache
@login_required
@require_safe
def telegram_delivery(request):
    if not owner_memberships(request.user).exists():
        raise Http404
    notices = owner_notices(request.user.pk)
    rows = notices.select_related(
        "recipient__user", "booking__cottage", "incident__resource",
    ).order_by("-pk")
    page = Paginator(rows, 20).get_page(request.GET.get("page"))
    return render(request, "bookings/owner_telegram_delivery.html", {
        "page": page, "queue": queue_status(notices, timezone.now()),
    })


@never_cache
@login_required
@require_POST
def retry_telegram_delivery(request, notice_id):
    if not 0 < notice_id <= 2**63 - 1:
        raise Http404
    try:
        queued = requeue_notice(request.user.pk, notice_id)
    except TelegramNotice.DoesNotExist as error:
        raise Http404 from error
    if queued:
        messages.success(request, _("Уведомление снова в очереди."))
    else:
        messages.error(request, _("Повтор недоступен. Проверьте привязку Telegram и состояние задачи."))
    return redirect("owner_telegram_delivery")


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def telegram_settings(request):
    owners = owner_memberships(request.user)
    if not owners.exists():
        raise Http404
    members = Membership.objects.filter(
        organization_id__in=owners.values("organization_id"),
        user__is_active=True,
    ).select_related("user", "organization")
    members = (members.filter(pk__in=owners) | members.filter(role=Membership.Role.CLEANER))
    pending_invites = TelegramInvite.objects.filter(
        membership_id=OuterRef("pk"), used_at__isnull=True, expires_at__gt=timezone.now(),
    )
    members = members.annotate(has_pending_invite=Exists(pending_invites))
    members = members.order_by("organization__name", "role", "pk")
    token_link = None
    if request.method == "POST":
        member_id = request.POST.get("membership", "")
        if not member_id.isascii() or not member_id.isdecimal() or len(member_id) > 18:
            raise Http404
        action = request.POST.get("action", "issue")
        with transaction.atomic():
            member = get_object_or_404(members.select_for_update(of=("self",)), pk=member_id)
            if action in ("revoke", "disconnect"):
                revoke_telegram_access(member.pk, disconnect=action == "disconnect")
                if action == "disconnect":
                    messages.success(request, _("Telegram отключён. Ожидающие ссылки отозваны."))
                else:
                    messages.success(request, _("Ссылка отозвана."))
                return redirect("owner_telegram")
            if action in ("digest-on", "digest-off") and member.role != Membership.Role.CLEANER:
                member.telegram_digest = action == "digest-on"
                member.save(update_fields=["telegram_digest"])
                messages.success(request, _("Утренняя сводка включена.") if member.telegram_digest else _("Утренняя сводка выключена."))
                return redirect("owner_telegram")
            if action != "issue":
                raise Http404
            if settings.TELEGRAM_BOT_USERNAME:
                token = issue_invite(member.pk, get_language())
                token_link = f"https://t.me/{settings.TELEGRAM_BOT_USERNAME}?start={token}"
    return render(
        request,
        "bookings/owner_telegram.html",
        {
            "members": members, "token_link": token_link,
            "bot_ready": bool(settings.TELEGRAM_BOT_USERNAME), "bot_username": settings.TELEGRAM_BOT_USERNAME,
        },
    )


@never_cache
@login_required
@require_safe
def help_page(request):
    """A plain-language guide to every part of the cabinet and what the numbers mean."""
    if not management_memberships(request.user.pk).exists():
        raise Http404
    return render(request, "bookings/owner_help.html")
