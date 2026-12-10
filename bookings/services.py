from datetime import timedelta
from hashlib import blake2b
from uuid import uuid4

from django.db import connection, transaction
from django.db.models import F, Q
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy

from .booking_terms import record_baseline, record_terms
from .models import (
    Booking, BookingDateChange, BookingDepositMovement, BookingPayment, BookingTermsVersion, CleaningTask, Cottage,
    CottageBlock, LateTransfer, Membership, OrganizationSubscription, ProductEvent, Promise, RecoveryOffer,
    Resource, ResourceReservation,
    TelegramNotice,
)
from .operations import cleaning_tasks_for_chat
from .promises import Slot, cottage_resource, local_time, recheck_slots, reserve_promises


HOLD_DURATION = timedelta(minutes=30)


class BookingRejected(Exception):
    pass


def blocking_bookings(bookings, *, check_in, check_out, now):
    return bookings.filter(check_in__lt=check_out, check_out__gt=check_in).filter(
        Q(status=Booking.Status.CONFIRMED)
        | Q(status=Booking.Status.HOLD, hold_expires_at__gt=now)
    )


def active_blocks(blocks, *, check_in, check_out):
    return blocks.filter(
        reopened_at__isnull=True, check_in__lt=check_out, check_out__gt=check_in,
    )


def ensure_dates_open(cottage_id, check_in, check_out):
    if active_blocks(
        CottageBlock.objects.filter(cottage_id=cottage_id), check_in=check_in, check_out=check_out,
    ).exists():
        raise BookingRejected(gettext("Владелец закрыл часть выбранных дат. Выберите другой период."))


def stay_price(cottage, check_in, check_out):
    nights = (check_out - check_in).days
    weeks, remaining_nights = divmod(nights, 7)
    weekend_nights = weeks * 2 + sum(
        (check_in.weekday() + offset) % 7 in (4, 5)
        for offset in range(remaining_nights)
    )
    return (
        (nights - weekend_nights) * cottage.weekday_price
        + weekend_nights * cottage.weekend_price
    )


def create_on_locked_cottage(
    cottage, *, check_in, check_out, guest_name, guest_phone, request_key,
    source, status, prepayment_amount=None, guest_count=None, services=(), cleaning_start=None,
):
    previous = Booking.objects.filter(cottage=cottage, request_key=request_key).first()
    if previous:
        submitted = (check_in, check_out, guest_name, guest_phone)
        original = (previous.check_in, previous.check_out, previous.guest_name, previous.guest_phone)
        source_matches = (
            previous.source == source
            or (source == Booking.Source.STOREFRONT and previous.source == Booking.Source.UNKNOWN)
        )
        # Keep the original slots for replay even after a replacement cancels them.
        previous_slots = set(previous.resource_reservations.filter(recovery_to__isnull=True).exclude(
            resource__kind=Resource.Kind.COTTAGE,
        ).values_list("resource_id", "start_at", "end_at"))
        same_slots = previous_slots == {(s.resource.pk, s.start_at, s.end_at) for s in services}
        if (submitted == original and source_matches and same_slots
                and previous.guest_count == guest_count and previous.planned_cleaning_start == cleaning_start) and (
            status == Booking.Status.HOLD or previous.prepayment_amount == prepayment_amount
        ):
            return previous, False
        raise BookingRejected(gettext("Эта форма уже отправлена. Обновите страницу для новой заявки."))

    now = timezone.now()
    if check_in < timezone.localdate(now) or check_out <= check_in:
        raise BookingRejected(gettext("Укажите будущие даты или заезд сегодня и более поздний выезд."))

    overlap = blocking_bookings(
        Booking.objects.filter(cottage=cottage),
        check_in=check_in, check_out=check_out, now=now,
    )
    if overlap.exists():
        raise BookingRejected(gettext("Часть выбранных дат уже занята. Выберите другие даты."))
    ensure_dates_open(cottage.pk, check_in, check_out)

    total_price = stay_price(cottage, check_in, check_out)
    if prepayment_amount is not None and not 0 <= prepayment_amount <= total_price:
        raise BookingRejected(gettext_lazy("Предоплата должна быть в пределах стоимости брони."))

    show_guest_payment = status == Booking.Status.HOLD and not cottage.is_demo
    requested_prepayment = None
    if show_guest_payment and cottage.requested_prepayment_amount:
        requested_prepayment = min(cottage.requested_prepayment_amount, total_price) or None

    booking = Booking.objects.create(
        cottage=cottage,
        request_key=request_key,
        guest_name=guest_name,
        guest_phone=guest_phone,
        guest_count=guest_count,
        planned_cleaning_start=cleaning_start,
        check_in=check_in,
        check_out=check_out,
        total_price=total_price,
        source=source,
        status=status,
        prepayment_amount=prepayment_amount,
        requested_prepayment_amount=requested_prepayment,
        prepayment_instructions=cottage.prepayment_instructions if show_guest_payment else "",
        prepaid_at=now if prepayment_amount else None,
        hold_expires_at=now + HOLD_DURATION if status == Booking.Status.HOLD else now,
    )
    reserve_promises(booking, services)
    if status == Booking.Status.CONFIRMED:
        record_terms(booking, BookingTermsVersion.Reason.CONFIRMED)
    return booking, True


@transaction.atomic
def reserve(
    cottage_id, *, check_in, check_out, guest_name, guest_phone, request_key,
    source=Booking.Source.STOREFRONT, guest_count=None, services=(),
):
    cottage = Cottage.objects.select_for_update().get(pk=cottage_id, is_published=True)
    digits = guest_phone.lstrip("+")
    limits = Booking.objects.filter(
        cottage__organization_id=cottage.organization_id, guest_phone__in=(digits, f"+{digits}"),
    )
    # Serialize the quota across cottages without keeping a separate table of guest identifiers.
    quota_key = int.from_bytes(
        blake2b(f"bosogo-hold:{cottage.organization_id}:{digits}".encode(), digest_size=8).digest(),
        "big", signed=True,
    )
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [quota_key])
    if not Booking.objects.filter(cottage=cottage, request_key=request_key).exists():
        now = timezone.now()
        subscription = OrganizationSubscription.objects.filter(organization_id=cottage.organization_id).first()
        if subscription and subscription.public_reservations_paused(timezone.localdate(now)):
            raise BookingRejected(gettext("Сейчас объект не принимает новые заявки через витрину."))
        if (limits.filter(status=Booking.Status.HOLD, hold_expires_at__gt=now).count() >= 3
                or limits.filter(productevent__name=ProductEvent.Name.HOLD_CREATED,
                                 created_at__gt=now - timedelta(minutes=1)).count() >= 8):
            raise BookingRejected(gettext("У вас несколько активных резервов. Дождитесь окончания одного из них."))
    booking, created = create_on_locked_cottage(
        cottage, check_in=check_in, check_out=check_out, guest_name=guest_name,
        guest_phone=guest_phone, request_key=request_key,
        source=source, status=Booking.Status.HOLD,
        guest_count=guest_count, services=services,
    )
    if not created:
        return booking
    ProductEvent.objects.create(booking=booking, name=ProductEvent.Name.HOLD_CREATED)
    owners = Membership.objects.filter(
        organization_id=cottage.organization_id,
        role=Membership.Role.OWNER,
        user__is_active=True,
        telegram_chat_id__isnull=False,
    )
    TelegramNotice.objects.bulk_create(
        TelegramNotice(booking=booking, recipient=owner, kind=TelegramNotice.Kind.HOLD_CREATED)
        for owner in owners
    )
    return booking


def management_memberships(user_id):
    return Membership.objects.filter(
        user_id=user_id, user__is_active=True,
        role__in=(Membership.Role.OWNER, Membership.Role.MANAGER),
    )


def managed_cottages(user_id):
    return Cottage.objects.filter(
        organization_id__in=management_memberships(user_id).values("organization_id"),
    )


@transaction.atomic
def create_manual_booking(user_id, cottage, *, hold=False, **fields):
    cottage = managed_cottages(user_id).select_for_update(of=("self",)).get(pk=cottage.pk)
    if hold and fields.get("prepayment_amount"):
        raise BookingRejected(gettext_lazy("Для резерва оставьте предоплату пустой и подтвердите её позже."))
    status = Booking.Status.HOLD if hold else Booking.Status.CONFIRMED
    booking, created = create_on_locked_cottage(cottage, status=status, **fields)
    if created and not hold:
        ProductEvent.objects.create(booking=booking, name=ProductEvent.Name.BOOKING_CONFIRMED)
    return booking


def managed_bookings(user_id):
    return Booking.objects.filter(cottage__in=managed_cottages(user_id))


@transaction.atomic
def block_dates(user_id, cottage, *, check_in, check_out, reason):
    cottage = managed_cottages(user_id).select_for_update(of=("self",)).get(pk=cottage.pk)
    now = timezone.now()
    if check_in < timezone.localdate(now) or check_out <= check_in:
        raise BookingRejected(gettext_lazy("Укажите сегодняшний или будущий день и более позднюю дату открытия."))
    blocks = CottageBlock.objects.filter(cottage=cottage)
    existing = blocks.filter(
        check_in=check_in, check_out=check_out, reason=reason, reopened_at__isnull=True,
    ).first()
    if existing:
        return existing
    if blocking_bookings(
        Booking.objects.filter(cottage=cottage), check_in=check_in, check_out=check_out, now=now,
    ).exists():
        raise BookingRejected(gettext_lazy("На эти даты уже есть бронь или активный резерв."))
    if active_blocks(blocks, check_in=check_in, check_out=check_out).exists():
        raise BookingRejected(gettext_lazy("Часть выбранных дат уже закрыта."))
    block = CottageBlock(cottage=cottage, check_in=check_in, check_out=check_out, reason=reason)
    save_cottage_blocks(cottage, [block], user_id)
    return block


def save_cottage_blocks(cottage, blocks, actor_id):
    resource = Resource.objects.select_for_update().get(pk=cottage_resource(cottage).pk)
    CottageBlock.objects.bulk_create(blocks)
    ResourceReservation.objects.bulk_create([
        ResourceReservation(
            resource=resource, cottage_block=block, actor_id=actor_id,
            start_at=local_time(block.check_in), end_at=local_time(block.check_out),
            status=ResourceReservation.Status.CONFIRMED, source=ResourceReservation.Source.MANUAL_BLOCK,
        ) for block in blocks
    ])


def reopen_cottage_blocks(blocks, now):
    block_ids = [block.pk for block in blocks]
    CottageBlock.objects.filter(pk__in=block_ids).update(reopened_at=now)
    ResourceReservation.objects.filter(cottage_block_id__in=block_ids).update(
        status=ResourceReservation.Status.CANCELLED,
    )


@transaction.atomic
def reopen_dates(user_id, block_id):
    owner_blocks = CottageBlock.objects.filter(cottage__in=managed_cottages(user_id), imported_from_ical=False)
    cottage_id = owner_blocks.values_list("cottage_id", flat=True).get(pk=block_id)
    managed_cottages(user_id).select_for_update(of=("self",)).get(pk=cottage_id)
    block = owner_blocks.get(pk=block_id, cottage_id=cottage_id)
    if block.reopened_at is None:
        reopen_cottage_blocks([block], timezone.now())


def lock_managed_booking(user_id, reference):
    scope = managed_bookings(user_id)
    cottage_id = scope.values_list("cottage_id", flat=True).get(reference=reference)
    cottage = Cottage.objects.select_for_update().get(pk=cottage_id)
    booking = scope.select_for_update(of=("self",), no_key=True).get(reference=reference, cottage=cottage)
    return cottage, booking


def date_change_quote(booking, check_in, check_out):
    now = timezone.now()
    today = timezone.localdate(now)
    if booking.status != Booking.Status.CONFIRMED or booking.check_in < today:
        raise BookingRejected(gettext_lazy("Перенос доступен для подтверждённой брони до начала проживания."))
    if check_in < today or check_out <= check_in:
        raise BookingRejected(gettext_lazy("Выберите дату заезда и более позднюю дату выезда."))
    if (check_in, check_out) == (booking.check_in, booking.check_out):
        raise BookingRejected(gettext_lazy("Выберите новые даты для переноса."))
    if blocking_bookings(
        Booking.objects.filter(cottage_id=booking.cottage_id).exclude(pk=booking.pk),
        check_in=check_in, check_out=check_out, now=now,
    ).exists():
        raise BookingRejected(gettext_lazy("На новые даты уже есть бронь или активный резерв."))
    ensure_dates_open(booking.cottage_id, check_in, check_out)
    total = stay_price(booking.cottage, check_in, check_out)
    if total < booking.amount_paid:
        raise BookingRejected(gettext_lazy("Новая стоимость меньше уже полученной оплаты. Сначала согласуйте возврат с гостем."))
    return total


def date_change_snapshot(booking):
    return [booking.check_in.isoformat(), booking.check_out.isoformat(), booking.total_price,
            booking.amount_paid]


@transaction.atomic
def reschedule_booking(user_id, reference, *, check_in, check_out, old, quoted_total):
    cottage, booking = lock_managed_booking(user_id, reference)
    if date_change_snapshot(booking) != old:
        if (booking.status == Booking.Status.CONFIRMED
                and (booking.check_in, booking.check_out, booking.total_price)
                == (check_in, check_out, quoted_total)
                and booking.amount_paid == old[3]):
            return booking
        raise BookingRejected(gettext_lazy("Бронь изменилась. Проверьте новые даты и стоимость ещё раз."))
    booking.cottage = cottage
    total = date_change_quote(booking, check_in, check_out)
    if total != quoted_total:
        raise BookingRejected(gettext_lazy("Тариф изменился. Проверьте новую стоимость перед сохранением."))
    if booking.planned_cleaning_start:
        booking.planned_cleaning_start += check_in - booking.check_in
    slots = recheck_slots(booking, check_in, check_out)
    terms_changed = (booking.check_in, booking.check_out, booking.total_price) != (check_in, check_out, total)
    if terms_changed:
        record_baseline(booking)
    BookingDateChange.objects.create(
        booking=booking, changed_by_id=user_id,
        old_check_in=booking.check_in, old_check_out=booking.check_out, old_total=booking.total_price,
        new_check_in=check_in, new_check_out=check_out, new_total=total,
    )
    booking.check_in, booking.check_out, booking.total_price = check_in, check_out, total
    booking.save(update_fields=["check_in", "check_out", "total_price", "planned_cleaning_start"])
    if not slots:
        reserve_promises(booking, require_future=False)
    else:
        booking.resource_reservations.filter(
            resource__kind=Resource.Kind.COTTAGE, status=ResourceReservation.Status.CONFIRMED,
        ).update(
            start_at=local_time(check_in), end_at=local_time(check_out),
        )
        booking.promises.filter(kind__in=(
            Promise.Kind.ACCESS, Promise.Kind.CLEANLINESS, Promise.Kind.HEATING, Promise.Kind.HOT_WATER, Promise.Kind.WIFI,
        )).update(
            due_at=local_time(check_in, 14), version=F("version") + 1,
            state=Promise.State.PLANNED, verified_at=None, verified_by=None,
            verification_valid_until=None, updated_at=timezone.now(),
        )
    if terms_changed:
        record_terms(booking, BookingTermsVersion.Reason.DATES)
        RecoveryOffer.objects.filter(
            original__booking=booking, superseded_at__isnull=True, recovery__isnull=True,
        ).update(superseded_at=timezone.now())
    return booking


@transaction.atomic
def confirm_prepayment(user_id, reference, amount):
    _, booking = lock_managed_booking(user_id, reference)
    if booking.status == Booking.Status.CONFIRMED and booking.prepayment_amount == amount:
        return booking
    if booking.status != Booking.Status.HOLD:
        raise BookingRejected(gettext_lazy("Эта заявка уже обработана."))
    now = timezone.now()
    if booking.hold_expires_at <= now:
        raise BookingRejected(gettext_lazy("Резерв истёк. Сверьте перевод и предложите гостю новую заявку."))
    if not 0 <= amount <= booking.total_price or (amount == 0 and booking.total_price):
        raise BookingRejected(gettext_lazy("Укажите полученную сумму от 1 сома до стоимости брони."))
    slots = recheck_slots(booking, booking.check_in, booking.check_out)
    booking.prepayment_amount = amount
    booking.prepaid_at = now
    booking.status = Booking.Status.CONFIRMED
    booking.save(update_fields=["prepayment_amount", "prepaid_at", "status"])
    if not slots:
        reserve_promises(booking, require_future=False)
    else:
        booking.resource_reservations.filter(status=ResourceReservation.Status.HELD).update(
            status=ResourceReservation.Status.CONFIRMED, hold_expires_at=None,
        )
    record_terms(booking, BookingTermsVersion.Reason.CONFIRMED)
    ProductEvent.objects.create(booking=booking, name=ProductEvent.Name.BOOKING_CONFIRMED)
    return booking


@transaction.atomic
def record_booking_payment(
    user_id, reference, *, amount, method, request_key, kind=BookingPayment.Kind.SUPPLEMENT, note="",
):
    _, booking = lock_managed_booking(user_id, reference)
    note = note.strip()
    previous = booking.payments.filter(request_key=request_key).first()
    if previous:
        if (previous.kind, previous.amount, previous.method, previous.note) == (kind, amount, method, note):
            return previous
        raise BookingRejected(gettext_lazy("Эта операция уже сохранена. Откройте новую форму."))
    if kind == BookingPayment.Kind.REFUND:
        if booking.status not in (Booking.Status.CONFIRMED, Booking.Status.COMPLETED, Booking.Status.CANCELLED):
            raise BookingRejected(gettext_lazy("Возврат доступен после подтверждения брони."))
        if not 0 < amount <= booking.amount_paid or not 1 <= len(note) <= 250:
            raise BookingRejected(gettext_lazy("Укажите причину и сумму в пределах полученной оплаты за проживание."))
    else:
        if kind != BookingPayment.Kind.SUPPLEMENT or booking.status not in (Booking.Status.CONFIRMED, Booking.Status.COMPLETED):
            raise BookingRejected(gettext_lazy("Доплата доступна для подтверждённой или завершённой брони."))
        if not 0 < amount <= booking.amount_due:
            raise BookingRejected(gettext_lazy("Сумма доплаты должна быть больше нуля и укладываться в остаток."))
    return booking.payments.create(
        request_key=request_key, kind=kind, amount=amount, method=method, note=note, recorded_by_id=user_id,
    )


@transaction.atomic
def record_deposit_movement(user_id, reference, *, kind, amount, note, request_key):
    _, booking = lock_managed_booking(user_id, reference)
    previous = booking.deposit_movements.filter(request_key=request_key).first()
    if previous:
        if (previous.kind, previous.amount, previous.note) == (kind, amount, note):
            return previous
        raise BookingRejected(gettext_lazy("Эта операция уже записана. Откройте новую форму."))
    if kind not in BookingDepositMovement.Kind.values or not 0 < amount <= 2**63 - 1 or len(note) > 250:
        raise BookingRejected(gettext_lazy("Проверьте вид операции и сумму."))
    if kind == BookingDepositMovement.Kind.RETAINED and not note.strip():
        raise BookingRejected(gettext_lazy("Укажите причину удержания."))
    if kind == BookingDepositMovement.Kind.RECEIVED:
        if booking.status != Booking.Status.CONFIRMED:
            raise BookingRejected(gettext_lazy("Принять залог можно по подтверждённой брони."))
    elif amount > booking.deposit_balance:
        raise BookingRejected(gettext_lazy("Сумма превышает остаток залога."))
    return booking.deposit_movements.create(
        request_key=request_key, kind=kind, amount=amount, note=note, recorded_by_id=user_id,
    )


@transaction.atomic
def record_late_transfer(user_id, reference, *, amount, reason):
    _, booking = lock_managed_booking(user_id, reference)
    if not booking.hold_expired:
        raise BookingRejected(gettext_lazy("Поздний перевод можно записать только для истёкшего резерва."))
    if not 0 < amount <= 2**63 - 1 or not reason.strip() or len(reason) > 250:
        raise BookingRejected(gettext_lazy("Укажите положительную сумму и причину перевода."))
    transfer, created = LateTransfer.objects.get_or_create(
        booking=booking,
        defaults={"amount": amount, "reason": reason, "recorded_by_id": user_id},
    )
    if not created and (transfer.amount, transfer.reason) != (amount, reason):
        raise BookingRejected(gettext_lazy("По этому резерву уже записан поздний перевод."))
    return transfer


@transaction.atomic
def resolve_late_transfer(user_id, reference, *, check_in=None, check_out=None):
    cottage, booking = lock_managed_booking(user_id, reference)
    transfer = LateTransfer.objects.select_related("replacement").get(booking=booking)
    refund = check_in is None and check_out is None
    if transfer.resolved_at:
        if refund and transfer.refunded:
            return transfer
        if transfer.replacement_id and (check_in, check_out) == (
            transfer.replacement.check_in, transfer.replacement.check_out,
        ):
            return transfer
        raise BookingRejected(gettext_lazy("Этот перевод уже обработан."))
    if not refund:
        shift = check_in - booking.check_in
        services = tuple(
            Slot(row.resource, row.start_at + shift, row.end_at + shift)
            for row in booking.resource_reservations.filter(status__in=(
                ResourceReservation.Status.HELD, ResourceReservation.Status.EXPIRED,
            )).exclude(resource__kind=Resource.Kind.COTTAGE).select_related("resource")
        )
        replacement, _ = create_on_locked_cottage(
            cottage, check_in=check_in, check_out=check_out,
            guest_name=booking.guest_name, guest_phone=booking.guest_phone,
            request_key=uuid4(), source=booking.source, status=Booking.Status.CONFIRMED,
            prepayment_amount=transfer.amount, guest_count=booking.guest_count, services=services,
        )
        transfer.replacement = replacement
        ProductEvent.objects.create(booking=replacement, name=ProductEvent.Name.BOOKING_CONFIRMED)
    transfer.resolved_at = timezone.now()
    transfer.resolved_by_id = user_id
    transfer.save(update_fields=["replacement", "resolved_at", "resolved_by"])
    return transfer


@transaction.atomic
def cancel_booking(user_id, reference):
    _, booking = lock_managed_booking(user_id, reference)
    if booking.status == Booking.Status.CANCELLED:
        return booking
    if booking.status not in (Booking.Status.HOLD, Booking.Status.CONFIRMED):
        raise BookingRejected(gettext_lazy("Отмена доступна для резерва или подтверждённой брони."))
    booking.status = Booking.Status.CANCELLED
    booking.save(update_fields=["status"])
    booking.resource_reservations.filter(status__in=(
        ResourceReservation.Status.HELD, ResourceReservation.Status.CONFIRMED,
    )).update(status=ResourceReservation.Status.CANCELLED)
    ProductEvent.objects.create(booking=booking, name=ProductEvent.Name.BOOKING_CANCELLED)
    return booking


@transaction.atomic
def anonymize_booking_guest(user_id, reference):
    _, booking = lock_managed_booking(user_id, reference)
    owner = Membership.objects.select_for_update(of=("self",)).filter(
        user_id=user_id, user__is_active=True,
        organization_id=booking.cottage.organization_id, role=Membership.Role.OWNER,
    ).first()
    if owner is None:
        raise Booking.DoesNotExist
    if booking.guest_anonymized_at:
        return
    if not booking.can_anonymize_guest:
        raise BookingRejected(gettext_lazy("Сначала закройте бронь, уборку и открытые операции по оплате и залогу."))
    booking.guest_name = gettext_lazy("Гость (контакты удалены)")
    booking.guest_phone = ""
    booking.guest_anonymized_at = timezone.now()
    booking.guest_anonymized_by_id = user_id
    booking.save(update_fields=[
        "guest_name", "guest_phone", "guest_anonymized_at", "guest_anonymized_by",
    ])


@transaction.atomic
def record_checkout(user_id, reference):
    cottage, booking = lock_managed_booking(user_id, reference)
    if booking.status == Booking.Status.COMPLETED:
        return CleaningTask.objects.get(booking=booking)
    if booking.status != Booking.Status.CONFIRMED or booking.check_in > timezone.localdate():
        raise BookingRejected(gettext_lazy("Оформить выезд можно после даты начала подтверждённой брони."))
    cleaner = Membership.objects.filter(
        pk=cottage.cleaner_id, organization_id=cottage.organization_id,
        role=Membership.Role.CLEANER, user__is_active=True,
    ).first()
    booking.status = Booking.Status.COMPLETED
    booking.save(update_fields=["status"])
    booking.resource_reservations.filter(
        status=ResourceReservation.Status.CONFIRMED, end_at__gt=timezone.now(),
    ).update(status=ResourceReservation.Status.CANCELLED)
    task = CleaningTask.objects.create(booking=booking, cleaner=cleaner)
    ProductEvent.objects.create(booking=booking, name=ProductEvent.Name.CHECKOUT_RECORDED)
    if cleaner:
        TelegramNotice.objects.create(
            booking=booking, recipient=cleaner, kind=TelegramNotice.Kind.CLEANING_CREATED
        )
    return task


def start_cleaning(task):
    if task.started_at is None and task.done_at is None:
        task.started_at = timezone.now()
        task.save(update_fields=["started_at"])
    return task


def finish_cleaning(task):
    if task.done_at is None:
        task.done_at = timezone.now()
        task.save(update_fields=["done_at"])
        ProductEvent.objects.create(booking_id=task.booking_id, name=ProductEvent.Name.CLEANING_COMPLETED)
    return task


def lock_dashboard_cleaning_task(user_id, reference):
    _, booking = lock_managed_booking(user_id, reference)
    return CleaningTask.objects.select_for_update().get(booking=booking)


@transaction.atomic
def start_cleaning_from_dashboard(user_id, reference):
    task = lock_dashboard_cleaning_task(user_id, reference)
    if task.done_at is not None:
        raise BookingRejected(gettext_lazy("Уборка уже завершена."))
    return start_cleaning(task)


@transaction.atomic
def finish_cleaning_from_dashboard(user_id, reference):
    return finish_cleaning(lock_dashboard_cleaning_task(user_id, reference))


def lock_telegram_cleaning_task(task_id, chat_id):
    task = cleaning_tasks_for_chat(chat_id).select_related("booking__cottage").select_for_update(of=("self",)).get(
        pk=task_id,
    )
    if not Membership.objects.select_for_update(of=("self",)).filter(
        pk=task.cleaner_id, telegram_chat_id=chat_id, role=Membership.Role.CLEANER, user__is_active=True,
        organization_id=task.booking.cottage.organization_id,
    ).exists():
        raise CleaningTask.DoesNotExist
    return task


@transaction.atomic
def start_cleaning_in_telegram(task_id, chat_id):
    return start_cleaning(lock_telegram_cleaning_task(task_id, chat_id))


@transaction.atomic
def finish_cleaning_in_telegram(task_id, chat_id):
    return finish_cleaning(lock_telegram_cleaning_task(task_id, chat_id))
