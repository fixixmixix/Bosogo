import hashlib
import logging
import secrets
from datetime import timedelta

import sentry_sdk
from django.db import transaction
from django.db.models import Count, F, Min, Q
from django.utils import timezone

from .language import OWNER_LANGUAGE_CODES
from .models import Booking, Membership, TelegramDeliveryHeartbeat, TelegramInvite, TelegramNotice


INVITE_LIFETIME = timedelta(minutes=20)
SEND_LEASE = timedelta(seconds=90)
MAX_ATTEMPTS = 8
logger = logging.getLogger(__name__)


def invalidate_pending_invites(membership, now):
    TelegramInvite.objects.filter(
        membership=membership, used_at__isnull=True, expires_at__gt=now,
    ).update(used_at=now)


@transaction.atomic
def revoke_telegram_access(membership_id, *, disconnect):
    membership = Membership.objects.select_for_update().get(pk=membership_id)
    invalidate_pending_invites(membership, timezone.now())
    if disconnect and membership.telegram_chat_id is not None:
        membership.telegram_chat_id = None
        membership.save(update_fields=["telegram_chat_id"])


@transaction.atomic
def issue_invite(membership_id, language=None):
    membership = Membership.objects.select_for_update().get(pk=membership_id)
    if language in OWNER_LANGUAGE_CODES and membership.telegram_language != language:
        membership.telegram_language = language
        membership.save(update_fields=["telegram_language"])
    now = timezone.now()
    invalidate_pending_invites(membership, now)
    token = secrets.token_urlsafe(24)
    TelegramInvite.objects.create(
        membership=membership, digest=hashlib.sha256(token.encode()).hexdigest(),
        expires_at=now + INVITE_LIFETIME,
    )
    return token


@transaction.atomic
def link_chat(token, chat_id):
    digest = hashlib.sha256(token.encode()).hexdigest()
    invite = TelegramInvite.objects.filter(digest=digest).first()
    if not invite:
        return None
    membership = Membership.objects.select_for_update().select_related("organization").filter(
        pk=invite.membership_id, user__is_active=True,
        role__in=(Membership.Role.OWNER, Membership.Role.CLEANER),
    ).first()
    if membership is None:
        return None
    invite = TelegramInvite.objects.filter(pk=invite.pk).first()
    now = timezone.now()
    if not invite or invite.used_at is not None or invite.expires_at <= now:
        return None
    membership.telegram_chat_id = chat_id
    membership.save(update_fields=["telegram_chat_id"])
    invite.used_at = now
    invite.save(update_fields=["used_at"])
    return membership.organization.name


def same_organization(notices):
    return notices.filter(
        Q(recipient__organization_id=F("booking__cottage__organization_id"))
        | Q(recipient__organization_id=F("incident__resource__organization_id")),
    )


def eligible_recipients(notices):
    return same_organization(notices).filter(
        recipient__telegram_chat_id__isnull=False, recipient__user__is_active=True,
    ).filter(
        Q(kind__in=(TelegramNotice.Kind.HOLD_CREATED, TelegramNotice.Kind.INCIDENT_OPENED),
          recipient__role=Membership.Role.OWNER)
        | Q(
            kind=TelegramNotice.Kind.CLEANING_CREATED, recipient__role=Membership.Role.CLEANER,
            recipient_id=F("booking__cleaning_task__cleaner_id"),
        ),
    )


def current_notices(notices, now):
    return eligible_recipients(notices).filter(
        Q(kind=TelegramNotice.Kind.HOLD_CREATED, booking__status=Booking.Status.HOLD,
          booking__hold_expires_at__gt=now)
        | Q(kind=TelegramNotice.Kind.CLEANING_CREATED, booking__cleaning_task__done_at__isnull=True)
        | Q(kind=TelegramNotice.Kind.INCIDENT_OPENED, incident__resolved_at__isnull=True),
    )


def record_delivery_heartbeat():
    TelegramDeliveryHeartbeat.objects.update_or_create(pk=1, defaults={"last_polled_at": timezone.now()})


def queue_status(notices, now):
    pending = Q(failed_at__isnull=True)
    ready = pending & Q(next_attempt_at__lte=now)
    counts = current_notices(notices, now).filter(
        sent_at__isnull=True, skipped_at__isnull=True,
    ).aggregate(
        ready=Count("pk", filter=ready),
        deferred=Count("pk", filter=pending & Q(next_attempt_at__gt=now)),
        failed=Count("pk", filter=Q(failed_at__isnull=False)),
        oldest_ready_at=Min("next_attempt_at", filter=ready),
    )
    oldest = counts.pop("oldest_ready_at")
    return {**counts, "oldest_ready_seconds": int((now - oldest).total_seconds()) if oldest else None}


def report_delivery_failure():
    logger.error("Telegram notification attempts exhausted")
    sentry_sdk.capture_message("Telegram notification attempts exhausted", level="error")


@transaction.atomic
def claim_notice():
    now = timezone.now()
    pending = eligible_recipients(TelegramNotice.objects.filter(
        sent_at__isnull=True, failed_at__isnull=True, skipped_at__isnull=True, next_attempt_at__lte=now,
    ))
    exhausted = pending.filter(attempts__gte=F("cycle_start_attempts") + MAX_ATTEMPTS).update(
        failed_at=now, last_error=TelegramNotice.DeliveryError.LEASE_EXPIRED,
    )
    if exhausted:
        transaction.on_commit(report_delivery_failure)
    notice = (
        pending.select_for_update(of=("self",), skip_locked=True)
        .select_related("recipient", "booking__cottage", "booking__cleaning_task")
        .order_by("next_attempt_at", "pk")
        .first()
    )
    if notice:
        notice.attempts += 1
        notice.last_attempt_at = now
        notice.next_attempt_at = now + SEND_LEASE
        notice.save(update_fields=["attempts", "last_attempt_at", "next_attempt_at"])
    return notice


def claimed_notice(notice):
    return TelegramNotice.objects.filter(
        pk=notice.pk, attempts=notice.attempts, cycle_start_attempts=notice.cycle_start_attempts,
        sent_at__isnull=True, failed_at__isnull=True, skipped_at__isnull=True,
    )


def acknowledge_notice(notice, *, sent=True):
    field = "sent_at" if sent else "skipped_at"
    claimed_notice(notice).update(**{field: timezone.now()})


def retry_notice(notice, retry_after=0, *, error=TelegramNotice.DeliveryError.API):
    now = timezone.now()
    cycle_attempts = notice.attempts - notice.cycle_start_attempts
    delay = max(retry_after, min(10 * 2 ** (cycle_attempts - 1), 900))
    changes = {"next_attempt_at": now + timedelta(seconds=delay), "last_error": error}
    if cycle_attempts >= MAX_ATTEMPTS:
        changes["failed_at"] = now
    updated = claimed_notice(notice).update(**changes)
    if updated and "failed_at" in changes:
        transaction.on_commit(report_delivery_failure)


def owner_notices(user_id):
    organizations = Membership.objects.filter(
        user_id=user_id, role=Membership.Role.OWNER, user__is_active=True,
    ).values("organization_id")
    return same_organization(TelegramNotice.objects.filter(recipient__organization_id__in=organizations))


def enqueue_incident_notice(incident):
    owners = Membership.objects.filter(
        organization_id=incident.resource.organization_id, role=Membership.Role.OWNER,
        user__is_active=True, telegram_chat_id__isnull=False,
    )
    TelegramNotice.objects.bulk_create([
        TelegramNotice(incident=incident, recipient=owner, kind=TelegramNotice.Kind.INCIDENT_OPENED)
        for owner in owners
    ])


@transaction.atomic
def requeue_notice(user_id, notice_id):
    notice = owner_notices(user_id).select_for_update(of=("self",)).get(pk=notice_id)
    now = timezone.now()
    if (notice.failed_at is None or notice.sent_at is not None or notice.skipped_at is not None
            or not current_notices(owner_notices(user_id), now).filter(pk=notice_id).exists()):
        return False
    notice.cycle_start_attempts = notice.attempts
    notice.next_attempt_at = now
    notice.failed_at = None
    notice.save(update_fields=["cycle_start_attempts", "next_attempt_at", "failed_at"])
    return True
