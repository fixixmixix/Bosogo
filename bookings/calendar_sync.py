from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST
from django.utils.translation import gettext_lazy as _

from .calendar_imports import apply_import_plan, encode_spans, plan_import, read_ical
from .calendar_network import CalendarDownloadError, SYNC_INTERVAL_MINUTES, download_calendar
from .dashboard import owned_cottages
from .models import Cottage, CottageCalendarSource, Membership


MANUAL_REFRESH_INTERVAL = timedelta(minutes=1)
MAX_REPORTED_CONFLICTS = 10


def schedule_next_attempt(source, now):
    if source is not None:
        source.last_attempt_at = now
        source.next_sync_at = now + timedelta(minutes=SYNC_INTERVAL_MINUTES)
        source.save(update_fields=["last_attempt_at", "next_sync_at"])
    return source


@transaction.atomic
def claim_calendar():
    now = timezone.now()
    source = CottageCalendarSource.objects.filter(next_sync_at__lte=now).order_by(
        "next_sync_at", "pk",
    ).select_for_update(skip_locked=True).first()
    return schedule_next_attempt(source, now)


@transaction.atomic
def claim_manual_refresh(sources, source_id):
    now = timezone.now()
    source = sources.filter(pk=source_id).filter(
        Q(last_attempt_at__isnull=True) | Q(last_attempt_at__lte=now - MANUAL_REFRESH_INTERVAL),
    ).select_for_update(skip_locked=True).first()
    return schedule_next_attempt(source, now)


@never_cache
@login_required
@require_POST
def refresh_calendar(request, cottage_id):
    if not 0 < cottage_id <= 2**63 - 1:
        raise Http404
    sources = CottageCalendarSource.objects.filter(
        cottage__in=owned_cottages(request.user), cottage_id=cottage_id, next_sync_at__isnull=False,
    )
    source = get_object_or_404(sources.only("pk"))
    claim = claim_manual_refresh(sources, source.pk)
    if claim is None:
        messages.warning(request, _("Подождите минуту перед повторной проверкой календаря."))
    else:
        outcome = sync_calendar(claim, actor_id=request.user.pk)
        if outcome == CottageCalendarSource.State.SYNCED:
            messages.success(request, _("Календарь обновлён."))
        elif outcome is not None:
            messages.warning(request, f"{CottageCalendarSource.State(outcome).label}. {_('Текущая занятость сохранена.')}")
    return redirect("owner_cottage_ical_import", cottage_id=cottage_id)


def owners_for(source, organization_id):
    return Membership.objects.filter(
        organization_id=organization_id, user_id=source.configured_by_id, user__is_active=True,
        role=Membership.Role.OWNER,
    )


def sync_calendar(claim, *, actor_id=None):
    state = CottageCalendarSource.State
    intervals = []
    outcome = state.REVOKED
    if owners_for(claim, claim.cottage.organization_id).exists():
        try:
            intervals = read_ical(download_calendar(claim.url))
        except CalendarDownloadError:
            outcome = state.UNAVAILABLE
        except ValidationError:
            outcome = state.INVALID
        else:
            outcome = state.SYNCED
    return finish_sync(claim, intervals, outcome, actor_id=actor_id)


@transaction.atomic
def finish_sync(claim, intervals, outcome, *, actor_id=None):
    state = CottageCalendarSource.State
    cottage = Cottage.objects.select_for_update().filter(pk=claim.cottage_id).first()
    if cottage is None:
        return None
    source = CottageCalendarSource.objects.select_for_update().filter(
        pk=claim.pk, last_attempt_at=claim.last_attempt_at,
    ).first()
    if source is None:
        return None
    now = timezone.now()
    source.conflict_spans = []
    if not owners_for(source, cottage.organization_id).select_for_update(of=("self",)).exists():
        outcome = state.REVOKED
        source.next_sync_at = None
    elif outcome == state.SYNCED:
        plan = plan_import(cottage, intervals, now)
        if plan.conflicts:
            outcome = state.CONFLICT
            source.conflict_spans = encode_spans(plan.conflicts[:MAX_REPORTED_CONFLICTS])
        else:
            apply_import_plan(cottage, plan, now, actor_id or source.configured_by_id)
            source.last_success_at = now
    source.state = outcome
    source.save(update_fields=["state", "last_success_at", "next_sync_at", "conflict_spans"])
    return outcome
