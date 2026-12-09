from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .calendar_imports import apply_import_plan, plan_import, read_ical
from .calendar_network import CalendarDownloadError, SYNC_INTERVAL_MINUTES, download_calendar
from .models import Cottage, CottageCalendarSource, Membership


@transaction.atomic
def claim_calendar():
    now = timezone.now()
    source = CottageCalendarSource.objects.filter(next_sync_at__lte=now).order_by(
        "next_sync_at", "pk",
    ).select_for_update(skip_locked=True).first()
    if source is not None:
        source.last_attempt_at = now
        source.next_sync_at = now + timedelta(minutes=SYNC_INTERVAL_MINUTES)
        source.save(update_fields=["last_attempt_at", "next_sync_at"])
    return source


def owners_for(source, organization_id):
    return Membership.objects.filter(
        organization_id=organization_id, user_id=source.configured_by_id, user__is_active=True,
        role=Membership.Role.OWNER,
    )


def sync_calendar(claim):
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
    return finish_sync(claim, intervals, outcome)


@transaction.atomic
def finish_sync(claim, intervals, outcome):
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
    if not owners_for(source, cottage.organization_id).select_for_update(of=("self",)).exists():
        outcome = state.REVOKED
        source.next_sync_at = None
    elif outcome == state.SYNCED:
        plan = plan_import(cottage, intervals, now)
        if plan.conflicts:
            outcome = state.CONFLICT
        else:
            apply_import_plan(cottage, plan, now, source.configured_by_id)
            source.last_success_at = now
    source.state = outcome
    source.save(update_fields=["state", "last_success_at", "next_sync_at"])
    return outcome
