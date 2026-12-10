from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Prefetch, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy

from .incidents import normalize_photo
from .models import Booking, CleaningIncident, CleaningTask, Cottage, Evidence, IncidentImpact, Membership, Promise, Resource
from .operations import SHIFT_UNAVAILABLE, cleaner_blocks, cleaner_resource, forecast_cleaners, next_cleaning_start
from .promises import local_time
from .resource_incidents import active_impacts
from .services import BookingRejected, lock_managed_booking, management_memberships


EVIDENCE_TTL = timedelta(hours=24)
PHOTO_RETENTION = timedelta(days=30)
CHECK_POLICIES = (
    Promise.Verification.STAFF_CHECK, Promise.Verification.MANUAL, Promise.Verification.PHOTO,
)


@dataclass(frozen=True)
class Preparation:
    deadline: datetime
    predicted_at: datetime | None
    slack_minutes: int | None
    task: CleaningTask | None
    shift_issue: str = ""


def preparation(booking, now):
    deadline = local_time(booking.check_in, 14)
    task = CleaningTask.objects.filter(
        booking__cottage_id=booking.cottage_id, booking__check_out=booking.check_in,
    ).select_related("cleaner__user", "cleaner__staff_resource").order_by("-created_at", "-pk").first()
    room = getattr(booking.cottage, "resource", None)
    if room is None or (task is None and booking.planned_cleaning_start is None):
        return Preparation(deadline, None, None, task)

    inspection = timedelta(minutes=room.inspection_minutes)
    duration = timedelta(minutes=room.cleaning_minutes)
    if task and task.done_at:
        predicted = task.done_at + inspection
    elif task and task.started_at:
        predicted = max(now, task.started_at + duration) + inspection
    else:
        start = max(now, booking.planned_cleaning_start or (task.created_at if task else now))
        plan = forecast_cleaners({task.cleaner_id}, now).get(task.pk) if task and task.cleaner_id else None
        if plan:
            if plan.shift_issue:
                return Preparation(deadline, None, None, task, plan.shift_issue)
            start = plan.shift_start or start
        staff = cleaner_resource(booking.cottage.cleaner, booking.cottage) if task is None else None
        if staff:
            blocks = cleaner_blocks(staff, now, start + timedelta(days=7))
            start = next_cleaning_start(staff, start, duration, blocks)
            if start is None:
                return Preparation(deadline, None, None, task, SHIFT_UNAVAILABLE)
        predicted = start + duration + inspection
    return Preparation(deadline, predicted, int((deadline - predicted) // timedelta(minutes=1)), task)


def can_check(booking, now):
    return booking.status == Booking.Status.CONFIRMED and now < local_time(booking.check_out, 12)


def latest_cottage_incident(booking):
    return CleaningIncident.objects.filter(
        task__booking__cottage_id=booking.cottage_id,
    ).order_by("-created_at", "-pk").values_list("created_at", flat=True).first()


def with_latest_evidence(promises):
    impacts = IncidentImpact.objects.filter(promise_id=OuterRef("pk"))
    latest = impacts.annotate(
        changed_at=Coalesce("incident__resolved_at", "incident__reported_at"),
    ).order_by("-changed_at").values("changed_at")[:1]
    return promises.annotate(
        has_open_incident=Exists(active_impacts(impacts)), incident_changed_at=Subquery(latest),
    ).prefetch_related(
        "resources",
        Prefetch("evidence", queryset=Evidence.objects.defer("photo").select_related("created_by")
                 .order_by("-created_at", "-pk")[:1], to_attr="latest_checks"),
    )


def assess(promise, prep, incident_at, now):
    State = Promise.State
    evidence = next(iter(promise.latest_checks), None)
    resources = list(promise.resources.all())
    if not can_check(promise.booking, now):
        if promise.booking.status == Booking.Status.HOLD and promise.booking.hold_expires_at > now:
            if promise.has_open_incident:
                return gettext_lazy("Заблокировано"), gettext_lazy("Ресурс затронут открытым инцидентом."), evidence
            return gettext_lazy("Запланировано"), gettext_lazy("После подтверждения брони можно записать проверку."), evidence
        return gettext_lazy("История"), "", evidence
    if promise.state in (State.FULFILLED, State.WAIVED):
        return promise.get_state_display(), "", evidence
    if promise.has_open_incident:
        return gettext_lazy("Заблокировано"), gettext_lazy("Ресурс затронут открытым инцидентом."), evidence
    if promise.state in (State.BLOCKED, State.UNAVAILABLE) or any(not r.is_active for r in resources):
        return gettext_lazy("Заблокировано"), gettext_lazy("Ресурс недоступен."), evidence

    issue = gettext_lazy("Нет проверки.")
    if evidence and (
        evidence.promise_version == promise.version and evidence.verification_policy == promise.verification_policy
    ):
        affected = any(r.cottage_id == promise.booking.cottage_id for r in resources)
        if promise.incident_changed_at and promise.incident_changed_at >= evidence.created_at:
            issue = gettext_lazy("После инцидента нужна повторная проверка.")
        elif affected and incident_at and incident_at >= evidence.created_at:
            issue = gettext_lazy("После проверки есть сообщение о поломке. Нужна повторная проверка.")
        elif promise.kind == Promise.Kind.CLEANLINESS and prep.task and (
            prep.task.done_at is None or prep.task.done_at > evidence.created_at
        ):
            issue = gettext_lazy("После проверки изменилось состояние уборки. Нужна повторная проверка.")
        elif evidence.valid_until <= max(now, promise.due_at):
            issue = gettext_lazy("Срок подтверждения истёк или закончится до дедлайна.")
        else:
            return gettext_lazy("Готово"), "", evidence
    elif evidence:
        issue = gettext_lazy("Условия проверки изменились. Нужна новая проверка.")
    if promise.kind == Promise.Kind.CLEANLINESS and prep.shift_issue:
        return gettext_lazy("Под риском"), prep.shift_issue, evidence
    if now >= promise.due_at or (
        promise.kind == Promise.Kind.CLEANLINESS and prep.slack_minutes is not None and prep.slack_minutes < 0
    ):
        return gettext_lazy("Опаздывает"), issue, evidence
    if promise.kind == Promise.Kind.CLEANLINESS and prep.predicted_at is None and evidence is None:
        return gettext_lazy("Недостаточно данных"), gettext("Укажите время начала уборки или оформите выезд предыдущего гостя.") + f" {issue}", evidence
    return gettext_lazy("Под риском"), issue, evidence


STAFF_CHECK_POLICIES = (Promise.Verification.STAFF_CHECK, Promise.Verification.PHOTO)


def staff_check_promises(chat_id):
    other_resources = Resource.objects.filter(promises=OuterRef("pk")).exclude(
        cottage_id=OuterRef("booking__cottage_id"),
    )
    return Promise.objects.filter(
        booking__cottage__cleaner__telegram_chat_id=chat_id,
        booking__cottage__cleaner__role=Membership.Role.CLEANER,
        booking__cottage__cleaner__user__is_active=True,
        booking__cottage__cleaner__organization_id=F("booking__cottage__organization_id"),
        resources__cottage_id=F("booking__cottage_id"),
        resources__organization_id=F("booking__cottage__organization_id"),
        verification_policy__in=STAFF_CHECK_POLICIES,
    ).filter(~Exists(other_resources))


def upcoming_staff_checks(chat_id, now):
    first_checkout = timezone.localdate(now)
    if now >= local_time(first_checkout, 12):
        first_checkout += timedelta(days=1)
    return staff_check_promises(chat_id).filter(
        booking__status=Booking.Status.CONFIRMED, booking__check_out__gte=first_checkout,
        due_at__lt=now + EVIDENCE_TTL,
    ).exclude(state__in=(Promise.State.FULFILLED, Promise.State.WAIVED))


@transaction.atomic
def record_staff_evidence(promise_id, chat_id, message_id, *, version, description, photo):
    scope = staff_check_promises(chat_id)
    cottage_id, booking_id = scope.values_list("booking__cottage_id", "booking_id").get(pk=promise_id)
    cottage = Cottage.objects.select_for_update().get(pk=cottage_id)
    booking = Booking.objects.select_for_update(no_key=True).get(pk=booking_id, cottage=cottage)
    promise = scope.select_for_update(of=("self",), no_key=True).get(pk=promise_id, booking=booking)
    promise.booking = booking
    cleaner = Membership.objects.select_for_update(of=("self",)).get(
        pk=cottage.cleaner_id, organization_id=cottage.organization_id, telegram_chat_id=chat_id,
        user__is_active=True, role=Membership.Role.CLEANER,
    )
    key = uuid5(NAMESPACE_URL, f"bosogo:staff-evidence:{chat_id}:{message_id}")
    return save_evidence(
        promise, user_id=cleaner.user_id, version=version, request_key=key, description=description, photo=photo,
    )


def lock_promise(user_id, reference, promise_id):
    _, booking = lock_managed_booking(user_id, reference)
    promise = booking.promises.select_for_update(no_key=True).get(pk=promise_id)
    promise.booking = booking
    return promise


def validate_check(promise, version, now):
    if promise.version != version:
        raise BookingRejected(gettext_lazy("Условия изменились. Откройте проверку заново."))
    if not can_check(promise.booking, now):
        raise BookingRejected(gettext_lazy("Проверку можно записать в действующей подтверждённой брони."))
    if promise.state in (Promise.State.FULFILLED, Promise.State.WAIVED):
        raise BookingRejected(gettext_lazy("Это обещание уже закрыто."))


@transaction.atomic
def change_policy(user_id, reference, promise_id, *, version, policy):
    promise = lock_promise(user_id, reference, promise_id)
    Membership.objects.select_for_update(of=("self",)).get(
        organization_id=promise.booking.cottage.organization_id, user_id=user_id, user__is_active=True,
        role=Membership.Role.OWNER,
    )
    validate_check(promise, version, timezone.now())
    if policy not in CHECK_POLICIES:
        raise BookingRejected(gettext_lazy("Выберите ручную проверку, чек-лист или фото."))
    if promise.verification_policy != policy:
        promise.verification_policy = policy
        promise.version += 1
        if promise.state == Promise.State.READY:
            promise.state = Promise.State.PLANNED
        promise.verified_at = promise.verified_by = promise.verification_valid_until = None
        promise.save(update_fields=[
            "verification_policy", "version", "state", "verified_at", "verified_by",
            "verification_valid_until", "updated_at",
        ])


@transaction.atomic
def record_evidence(user_id, reference, promise_id, *, version, request_key, description, photo):
    promise = lock_promise(user_id, reference, promise_id)
    booking = promise.booking
    management_memberships(user_id).select_for_update(of=("self",)).get(
        organization_id=booking.cottage.organization_id,
    )
    return save_evidence(
        promise, user_id=user_id, version=version, request_key=request_key, description=description, photo=photo,
    )


def save_evidence(promise, *, user_id, version, request_key, description, photo):
    booking = promise.booking
    photo = normalize_photo(photo) if photo is not None else None
    previous = promise.evidence.filter(request_key=request_key).first()
    if previous:
        previous_photo = bytes(previous.photo) if previous.photo is not None else None
        if (previous.promise_version, previous.created_by_id, previous.description, previous_photo) != (
            version, user_id, description, photo,
        ):
            raise BookingRejected(gettext_lazy("Эта форма уже отправлена. Откройте новую проверку."))
        return previous

    now = timezone.now()
    validate_check(promise, version, now)
    if promise.verification_policy not in CHECK_POLICIES:
        raise BookingRejected(gettext_lazy("Для этого способа проверки нужна другая форма подтверждения."))
    if promise.verification_policy == Promise.Verification.PHOTO and photo is None:
        raise BookingRejected(gettext_lazy("Для этой проверки обязательно фото JPEG."))
    if now + EVIDENCE_TTL <= promise.due_at:
        raise BookingRejected(gettext_lazy("Запишите проверку менее чем за 24 часа до дедлайна."))
    resources = list(Resource.objects.filter(promises=promise).order_by("pk").select_for_update())
    if active_impacts(promise.incident_impacts.all()).exists():
        raise BookingRejected(gettext_lazy("Сначала устраните инцидент, затронувший это обещание."))
    if not resources or promise.state in (Promise.State.BLOCKED, Promise.State.UNAVAILABLE) or any(
        not resource.is_active for resource in resources
    ):
        raise BookingRejected(gettext_lazy("Проверьте доступность ресурсов, прежде чем подтверждать готовность."))

    task = None
    if promise.kind == Promise.Kind.CLEANLINESS:
        task = preparation(booking, now).task
        previous_stay = Booking.objects.filter(
            cottage_id=booking.cottage_id, check_out=booking.check_in, status=Booking.Status.CONFIRMED,
        ).exists()
        if previous_stay or (task is not None and task.done_at is None):
            raise BookingRejected(gettext_lazy("Сначала оформите предыдущий выезд и завершите уборку."))
    evidence = promise.evidence.create(
        task=task, promise_version=promise.version, verification_policy=promise.verification_policy,
        request_key=request_key, created_by_id=user_id, created_at=now, valid_until=now + EVIDENCE_TTL,
        kind=Evidence.Kind.PHOTO if photo is not None else Evidence.Kind.CHECKBOX,
        description=description, photo=photo,
    )
    promise.state = Promise.State.READY
    promise.verified_by_id = user_id
    promise.verified_at = now
    promise.verification_valid_until = evidence.valid_until
    promise.save(update_fields=["state", "verified_by", "verified_at", "verification_valid_until", "updated_at"])
    return evidence
