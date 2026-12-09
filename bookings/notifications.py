import hashlib
import secrets
from datetime import timedelta

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from .models import Membership, TelegramInvite, TelegramNotice


INVITE_LIFETIME = timedelta(minutes=20)
SEND_LEASE = timedelta(seconds=90)
MAX_ATTEMPTS = 8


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
def issue_invite(membership_id):
    membership = Membership.objects.select_for_update().get(pk=membership_id)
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


@transaction.atomic
def claim_notice():
    now = timezone.now()
    pending = TelegramNotice.objects.filter(
        sent_at__isnull=True, failed_at__isnull=True,
        next_attempt_at__lte=now,
        recipient__telegram_chat_id__isnull=False, recipient__user__is_active=True,
        recipient__organization_id=F("booking__cottage__organization_id"),
    ).filter(
        Q(kind=TelegramNotice.Kind.HOLD_CREATED, recipient__role=Membership.Role.OWNER)
        | Q(
            kind=TelegramNotice.Kind.CLEANING_CREATED, recipient__role=Membership.Role.CLEANER,
            recipient_id=F("booking__cleaning_task__cleaner_id"),
        ),
    )
    pending.filter(attempts__gte=MAX_ATTEMPTS).update(failed_at=now)
    notice = (
        pending.select_for_update(of=("self",), skip_locked=True)
        .select_related("recipient", "booking__cottage", "booking__cleaning_task")
        .order_by("next_attempt_at", "pk")
        .first()
    )
    if notice:
        notice.attempts += 1
        notice.next_attempt_at = now + SEND_LEASE
        notice.save(update_fields=["attempts", "next_attempt_at"])
    return notice


def acknowledge_notice(notice):
    TelegramNotice.objects.filter(pk=notice.pk, attempts=notice.attempts).update(
        sent_at=timezone.now()
    )


def retry_notice(notice, retry_after=0):
    now = timezone.now()
    delay = max(retry_after, min(10 * 2 ** (notice.attempts - 1), 900))
    changes = {"next_attempt_at": now + timedelta(seconds=delay)}
    if notice.attempts >= MAX_ATTEMPTS:
        changes["failed_at"] = now
    TelegramNotice.objects.filter(pk=notice.pk, attempts=notice.attempts).update(**changes)
