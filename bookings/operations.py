from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db.models import F, OuterRef, Subquery
from django.utils import timezone

from .models import Booking, CleaningTask, Membership, Resource
from .promises import local_time


@dataclass(frozen=True)
class CleaningPlan:
    estimated_minutes: int
    deadline_at: datetime | None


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
    ).exclude(pk=OuterRef("booking_id")).order_by("check_in", "pk").values("check_in")[:1]
    return (
        tasks.filter(done_at__isnull=True)
        .annotate(next_check_in=Subquery(next_stay))
        .select_related("booking__cottage__resource")
        .order_by(F("next_check_in").asc(nulls_last=True), "created_at", "pk")
    )


def cleaning_plan(task):
    resource = getattr(task.booking.cottage, "resource", None)
    estimated = resource.cleaning_minutes if resource else Resource.DEFAULT_CLEANING_MINUTES
    inspection = resource.inspection_minutes if resource else Resource.DEFAULT_INSPECTION_MINUTES
    deadline = (
        local_time(task.next_check_in, 14) - timedelta(minutes=inspection) if task.next_check_in else None
    )
    return CleaningPlan(estimated, deadline)
