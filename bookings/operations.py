from bisect import insort
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db.models import F, OuterRef, Subquery
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from .models import Booking, CleaningTask, Membership, Resource
from .promises import active_slots, local_time, resource_outages, working_windows


@dataclass(frozen=True)
class CleaningPlan:
    estimated_minutes: int
    deadline_at: datetime | None
    shift_start: datetime | None = None
    shift_issue: str = ""


SHIFT_UNAVAILABLE = _("У смотрителя нет подходящего рабочего окна на ближайшие 7 дней.")
CLEANING_OVERRUN = _("Смотритель ещё не завершил уборку, которая уже вышла за расчётное время.")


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


def cleaner_blocks(resource, now, horizon):
    if resource is None:
        return []
    blocks = list(active_slots(now).filter(
        resource=resource, start_at__lt=horizon, end_at__gt=now,
    ).order_by("start_at", "end_at").values_list("start_at", "end_at"))
    blocks.extend(
        (start, end or horizon)
        for start, end in resource_outages(resource.pk, now, horizon).values_list("reported_at", "expected_end")
    )
    return sorted(blocks)


def next_cleaning_start(resource, earliest, duration, blocks):
    if resource and not resource.is_active:
        return None
    horizon = earliest + timedelta(days=7)
    hours = resource.weekly_hours if resource else None
    for opens, closes in working_windows(hours, earliest, horizon):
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


def upcoming_cleaning_tasks(tasks, now=None):
    next_stay = Booking.objects.filter(
        cottage_id=OuterRef("booking__cottage_id"),
        status=Booking.Status.CONFIRMED,
        check_in__gte=OuterRef("booking__check_in"),
        check_out__gt=timezone.localdate(now),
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


def cleaning_details(task):
    resource = getattr(task.booking.cottage, "resource", None)
    estimated = resource.cleaning_minutes if resource else Resource.DEFAULT_CLEANING_MINUTES
    inspection = resource.inspection_minutes if resource else Resource.DEFAULT_INSPECTION_MINUTES
    deadline = (
        local_time(task.next_check_in, 14) - timedelta(minutes=inspection) if task.next_check_in else None
    )
    return CleaningPlan(estimated, deadline)


def earliest_cleaning_start(task, now):
    return max(now, task.created_at, task.next_cleaning_start or now)


def forecast_cleaners(cleaner_ids, now):
    if not cleaner_ids:
        return {}
    tasks = upcoming_cleaning_tasks(CleaningTask.objects.filter(
        cleaner_id__in=cleaner_ids, cleaner__role=Membership.Role.CLEANER, cleaner__user__is_active=True,
        cleaner__organization_id=F("booking__cottage__organization_id"),
    ), now)
    groups = defaultdict(list)
    for task in tasks:
        groups[task.cleaner_id].append((task, cleaning_details(task)))

    result = {}
    for group in groups.values():
        representative = group[0][0]
        staff = cleaner_resource(representative.cleaner, representative.booking.cottage)
        horizon = max(earliest_cleaning_start(task, now) for task, _ in group) + timedelta(days=7)
        blocks = cleaner_blocks(staff, now, horizon)
        overrun = False
        for task, plan in group:
            if task.started_at:
                expected_end = task.started_at + timedelta(minutes=plan.estimated_minutes)
                if expected_end <= now:
                    overrun = True
                else:
                    insort(blocks, (now, expected_end))
                result[task.pk] = plan

        # Place earlier deadlines first. Existing blocks still allow another task to use gaps.
        group.sort(key=lambda row: (row[1].deadline_at is None, row[1].deadline_at, row[0].created_at, row[0].pk))
        for task, plan in group:
            if task.started_at:
                continue
            duration = timedelta(minutes=plan.estimated_minutes)
            earliest = earliest_cleaning_start(task, now)
            start = None if overrun else next_cleaning_start(staff, earliest, duration, blocks)
            if start is not None:
                insort(blocks, (start, start + duration))
            issue = "" if start is not None else (CLEANING_OVERRUN if overrun else SHIFT_UNAVAILABLE)
            result[task.pk] = CleaningPlan(plan.estimated_minutes, plan.deadline_at, start, issue)
    return result


def cleaning_plans(tasks, now):
    scheduled = forecast_cleaners({task.cleaner_id for task in tasks if task.cleaner_id}, now)
    return {task.pk: scheduled.get(task.pk) or cleaning_details(task) for task in tasks}
