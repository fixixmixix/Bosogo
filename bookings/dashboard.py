import uuid
from datetime import date, timedelta

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Count
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from .forms import ManualBookingForm
from .models import Booking, CleaningTask, Cottage, Membership, ProductEvent, TelegramNotice
from .notifications import issue_invite
from .services import (
    BookingRejected,
    blocking_bookings,
    cancel_booking,
    confirm_prepayment,
    create_manual_booking,
    finish_cleaning_as_owner,
    owner_bookings,
    owner_cottages,
    record_checkout,
)


class PrepaymentForm(forms.Form):
    amount = forms.IntegerField(label="Получено, сом", min_value=0, max_value=2**63 - 1)


def owner_memberships(user):
    return Membership.objects.filter(user=user, role=Membership.Role.OWNER)


@never_cache
@login_required
@require_safe
def home(request):
    memberships = owner_memberships(request.user)
    if not memberships.exists():
        raise Http404
    bookings = (
        owner_bookings(request.user.pk)
        .select_related("cottage", "cleaning_task")
        .order_by("-created_at", "-pk")
    )
    page = Paginator(bookings, 20).get_page(request.GET.get("page"))
    return render(request, "bookings/owner_home.html", {"page": page})


@never_cache
@login_required
@require_safe
def calendar(request):
    if not owner_memberships(request.user).exists():
        raise Http404
    window = timedelta(days=14)
    now = timezone.now()
    today = timezone.localdate(now)
    try:
        start = date.fromisoformat(request.GET.get("start", today.isoformat()))
    except ValueError:
        start = today
    start = min(start, date.max - window)
    end = start + window
    days = [start + timedelta(days=offset) for offset in range(window.days)]
    occupied = {}
    bookings = blocking_bookings(
        owner_bookings(request.user.pk), check_in=start, check_out=end, now=now,
    ).order_by("status", "pk")
    for booking in bookings:
        first = max(start, booking.check_in)
        nights = (min(end, booking.check_out) - first).days
        for offset in range(nights):
            occupied.setdefault((booking.cottage_id, first + timedelta(days=offset)), booking)
    rows = [
        (cottage, [occupied.get((cottage.pk, day)) for day in days])
        for cottage in owner_cottages(request.user.pk).order_by("name", "pk")
    ]
    return render(request, "bookings/owner_calendar.html", {
        "days": days,
        "today": today,
        "rows": rows,
        "previous_date": start - min(window, start - date.min),
        "next_date": min(end, date.max - window),
    })


@never_cache
@login_required
@require_safe
def statistics(request):
    if not owner_memberships(request.user).exists():
        raise Http404
    include_demo = request.GET.get("demo") == "1"
    bookings = owner_bookings(request.user.pk)
    if not include_demo:
        bookings = bookings.filter(cottage__is_demo=False)
    events = ProductEvent.objects.filter(
        booking__in=bookings, occurred_at__gte=timezone.now() - timedelta(days=30),
    )
    totals = dict(events.values_list("name").annotate(total=Count("pk")))
    confirmed = events.filter(name=ProductEvent.Name.BOOKING_CONFIRMED)
    by_source = dict(confirmed.values_list("booking__source").annotate(total=Count("pk")))
    return render(
        request,
        "bookings/owner_statistics.html",
        {
            "include_demo": include_demo,
            "metrics": [(label, totals.get(name, 0)) for name, label in ProductEvent.Name.choices],
            "sources": [(label, by_source[source]) for source, label in Booking.Source.choices
                        if source in by_source],
        },
    )


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def add_booking(request):
    if not owner_memberships(request.user).exists():
        raise Http404
    today = timezone.localdate()
    form = ManualBookingForm(
        request.POST if request.method == "POST" else None,
        cottages=owner_cottages(request.user.pk), initial={"request_key": uuid.uuid4()},
        label_suffix="",
    )
    form.fields["check_in"].widget.attrs["min"] = today.isoformat()
    form.fields["check_out"].widget.attrs["min"] = (today + timedelta(days=1)).isoformat()
    status = 200
    if request.method == "POST":
        if form.is_valid():
            try:
                booking = create_manual_booking(request.user.pk, **form.cleaned_data)
            except Cottage.DoesNotExist as error:
                raise Http404 from error
            except BookingRejected as error:
                form.add_error(None, str(error))
                status = 409
            else:
                messages.success(request, "Бронь сохранена. Даты заняты.")
                return redirect("owner_booking", reference=booking.reference)
        else:
            status = 400
    return render(request, "bookings/owner_add_booking.html", {"form": form}, status=status)


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def booking_detail(request, reference):
    booking = get_object_or_404(
        owner_bookings(request.user.pk).select_related("cottage", "cleaning_task__cleaner"),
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
                messages.success(request, "Предоплата отмечена. Бронь подтверждена.")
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

    return render(
        request,
        "bookings/owner_booking.html",
        {
            "booking": booking,
            "form": form,
            "cleaning": cleaning,
            "notice": notice,
            "today": timezone.localdate(),
        },
        status=status,
    )


OWNER_ACTIONS = {
    "cancel": (cancel_booking, "Бронь отменена. Даты снова доступны."),
    "checkout": (record_checkout, "Выезд оформлен. Задача на уборку создана."),
    "cleaned": (finish_cleaning_as_owner, "Уборка завершена."),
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
    return redirect("owner_booking", reference=reference)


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
    members = members.order_by("organization__name", "role", "pk")
    token_link = None
    if request.method == "POST":
        member_id = request.POST.get("membership", "")
        if not member_id.isascii() or not member_id.isdecimal() or len(member_id) > 18:
            raise Http404
        member = get_object_or_404(members, pk=member_id)
        if settings.TELEGRAM_BOT_USERNAME:
            token = issue_invite(member.pk)
            token_link = f"https://t.me/{settings.TELEGRAM_BOT_USERNAME}?start={token}"
    return render(
        request,
        "bookings/owner_telegram.html",
        {"members": members, "token_link": token_link, "bot_ready": bool(settings.TELEGRAM_BOT_USERNAME)},
    )
