from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db.models import F, OuterRef, Subquery
from django.utils import timezone

from .models import Booking, CleaningTask, Membership, Resource
from .promises import active_slots, local_time, working_windows


@dataclass(frozen=True)
class CleaningPlan:
    estimated_minutes: int
    deadline_at: datetime | None
    shift_start: datetime | None = None
    shift_issue: str = ""


SHIFT_UNAVAILABLE = "У смотрителя нет подходящего рабочего окна на ближайшие 7 дней."


def cleaner_resource(cleaner, cottage):
    if (
        cleaner is None or cleaner.organization_id != cottage.organization_id
        or cleaner.role != Membership.Role.CLEANER or not cleaner.user.is_active
    ):
        return None
    resource = getattr(cleaner, "staff_resource", None)
    if resource and resource.organization_id == cottage.organization_id:
        return resource
    return None


def next_cleaning_start(resource, earliest, duration, now):
    if not resource.is_active:
        return None
    horizon = earliest + timedelta(days=7)
    blocks = list(active_slots(now).filter(
        resource=resource, start_at__lt=horizon, end_at__gt=earliest,
    ).order_by("start_at").values_list("start_at", "end_at"))
    for opens, closes in working_windows(resource.weekly_hours, earliest, horizon):
        candidate = opens
        for starts_at, ends_at in blocks:
            if starts_at >= candidate + duration:
                break
            candidate = max(candidate, ends_at)
        if candidate + duration <= closes:
            return candidate
    return None


def cleaning_tasks_for_chat(chat_id):
    return CleaningTask.objects.filter(
        cleaner__telegram_chat_id=chat_id,
        cleaner__role=Membership.Role.CLEANER,
        cleaner__user__is_active=True,
        cleaner__organization_id=F("booking__cottage__organization_id"),
    )


def upcoming_cleaning_tasks(tasks):
    next_stay = Booking.objects.filter(
        cottage_id=OuterRef("booking__cottage_id"),
        status=Booking.Status.CONFIRMED,
        check_in__gte=OuterRef("booking__check_in"),
        check_out__gt=timezone.localdate(),
    ).exclude(pk=OuterRef("booking_id")).order_by("check_in", "pk")
    return (
        tasks.filter(done_at__isnull=True)
        .annotate(
            next_check_in=Subquery(next_stay.values("check_in")[:1]),
            next_cleaning_start=Subquery(next_stay.values("planned_cleaning_start")[:1]),
        )
        .select_related("booking__cottage__resource", "cleaner__user", "cleaner__staff_resource")
        .order_by(F("next_check_in").asc(nulls_last=True), "created_at", "pk")
    )


def cleaning_plan(task):
    resource = getattr(task.booking.cottage, "resource", None)
    estimated = resource.cleaning_minutes if resource else Resource.DEFAULT_CLEANING_MINUTES
    inspection = resource.inspection_minutes if resource else Resource.DEFAULT_INSPECTION_MINUTES
    deadline = (
        local_time(task.next_check_in, 14) - timedelta(minutes=inspection) if task.next_check_in else None
    )
    staff = cleaner_resource(task.cleaner, task.booking.cottage)
    if not staff or task.started_at or task.done_at:
        return CleaningPlan(estimated, deadline)
    now = timezone.now()
    earliest = max(now, task.created_at, task.next_cleaning_start or now)
    shift = next_cleaning_start(staff, earliest, timedelta(minutes=estimated), now)
    return CleaningPlan(estimated, deadline, shift, "" if shift else SHIFT_UNAVAILABLE)
