from datetime import timedelta

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from .models import Booking, CleaningTask, Cottage, Membership, ProductEvent, TelegramNotice


HOLD_DURATION = timedelta(minutes=30)


class BookingRejected(Exception):
    pass


def blocking_bookings(bookings, *, check_in, check_out, now):
    return bookings.filter(check_in__lt=check_out, check_out__gt=check_in).filter(
        Q(status=Booking.Status.CONFIRMED)
        | Q(status=Booking.Status.HOLD, hold_expires_at__gt=now)
    )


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
    source, status, prepayment_amount=None,
):
    previous = Booking.objects.filter(cottage=cottage, request_key=request_key).first()
    if previous:
        submitted = (check_in, check_out, guest_name, guest_phone)
        original = (previous.check_in, previous.check_out, previous.guest_name, previous.guest_phone)
        source_matches = (
            previous.source == source
            or (source == Booking.Source.STOREFRONT and previous.source == Booking.Source.UNKNOWN)
        )
        if submitted == original and source_matches and (
            status == Booking.Status.HOLD or previous.prepayment_amount == prepayment_amount
        ):
            return previous, False
        raise BookingRejected("Эта форма уже отправлена. Обновите страницу для новой заявки.")

    now = timezone.now()
    if check_in < timezone.localdate(now) or check_out <= check_in:
        raise BookingRejected("Укажите будущие даты или заезд сегодня и более поздний выезд.")

    overlap = blocking_bookings(
        Booking.objects.filter(cottage=cottage),
        check_in=check_in, check_out=check_out, now=now,
    )
    if overlap.exists():
        raise BookingRejected("Часть выбранных дат уже занята. Выберите другие даты.")

    total_price = stay_price(cottage, check_in, check_out)
    if prepayment_amount is not None and not 0 <= prepayment_amount <= total_price:
        raise BookingRejected("Предоплата должна быть в пределах стоимости брони.")

    booking = Booking.objects.create(
        cottage=cottage,
        request_key=request_key,
        guest_name=guest_name,
        guest_phone=guest_phone,
        check_in=check_in,
        check_out=check_out,
        total_price=total_price,
        source=source,
        status=status,
        prepayment_amount=prepayment_amount,
        prepaid_at=now if prepayment_amount else None,
        hold_expires_at=now + HOLD_DURATION if status == Booking.Status.HOLD else now,
    )
    return booking, True


@transaction.atomic
def reserve(cottage_id, *, check_in, check_out, guest_name, guest_phone, request_key):
    cottage = Cottage.objects.select_for_update().get(pk=cottage_id, is_published=True)
    booking, created = create_on_locked_cottage(
        cottage, check_in=check_in, check_out=check_out, guest_name=guest_name,
        guest_phone=guest_phone, request_key=request_key,
        source=Booking.Source.STOREFRONT, status=Booking.Status.HOLD,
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


def owner_cottages(user_id):
    return Cottage.objects.filter(
        organization__membership__user_id=user_id,
        organization__membership__role=Membership.Role.OWNER,
    )


@transaction.atomic
def create_manual_booking(user_id, cottage, **fields):
    cottage = owner_cottages(user_id).select_for_update(of=("self",)).get(pk=cottage.pk)
    booking, created = create_on_locked_cottage(cottage, status=Booking.Status.CONFIRMED, **fields)
    if created:
        ProductEvent.objects.create(booking=booking, name=ProductEvent.Name.BOOKING_CONFIRMED)
    return booking


def owner_bookings(user_id):
    return Booking.objects.filter(cottage__in=owner_cottages(user_id))


def lock_owner_booking(user_id, reference):
    scope = owner_bookings(user_id)
    cottage_id = scope.values_list("cottage_id", flat=True).get(reference=reference)
    cottage = Cottage.objects.select_for_update().get(pk=cottage_id)
    booking = scope.select_for_update(of=("self",)).get(reference=reference, cottage=cottage)
    return cottage, booking


@transaction.atomic
def confirm_prepayment(user_id, reference, amount):
    _, booking = lock_owner_booking(user_id, reference)
    if booking.status == Booking.Status.CONFIRMED and booking.prepayment_amount == amount:
        return booking
    if booking.status != Booking.Status.HOLD:
        raise BookingRejected("Эта заявка уже обработана.")
    now = timezone.now()
    if booking.hold_expires_at <= now:
        raise BookingRejected("Резерв истёк. Сверьте перевод и предложите гостю новую заявку.")
    if not 0 <= amount <= booking.total_price or (amount == 0 and booking.total_price):
        raise BookingRejected("Укажите полученную сумму от 1 сома до стоимости брони.")
    booking.prepayment_amount = amount
    booking.prepaid_at = now
    booking.status = Booking.Status.CONFIRMED
    booking.save(update_fields=["prepayment_amount", "prepaid_at", "status"])
    ProductEvent.objects.create(booking=booking, name=ProductEvent.Name.BOOKING_CONFIRMED)
    return booking


@transaction.atomic
def cancel_booking(user_id, reference):
    _, booking = lock_owner_booking(user_id, reference)
    if booking.status == Booking.Status.CANCELLED:
        return booking
    if booking.status not in (Booking.Status.HOLD, Booking.Status.CONFIRMED):
        raise BookingRejected("Отмена доступна для резерва или подтверждённой брони.")
    booking.status = Booking.Status.CANCELLED
    booking.save(update_fields=["status"])
    return booking


@transaction.atomic
def record_checkout(user_id, reference):
    cottage, booking = lock_owner_booking(user_id, reference)
    if booking.status == Booking.Status.COMPLETED:
        return CleaningTask.objects.get(booking=booking)
    if booking.status != Booking.Status.CONFIRMED or booking.check_in > timezone.localdate():
        raise BookingRejected("Оформить выезд можно после даты начала подтверждённой брони.")
    cleaner = Membership.objects.filter(
        pk=cottage.cleaner_id, organization_id=cottage.organization_id,
        role=Membership.Role.CLEANER, user__is_active=True,
    ).first()
    booking.status = Booking.Status.COMPLETED
    booking.save(update_fields=["status"])
    task = CleaningTask.objects.create(booking=booking, cleaner=cleaner)
    ProductEvent.objects.create(booking=booking, name=ProductEvent.Name.CHECKOUT_RECORDED)
    if cleaner:
        TelegramNotice.objects.create(
            booking=booking, recipient=cleaner, kind=TelegramNotice.Kind.CLEANING_CREATED
        )
    return task


def finish_cleaning(task):
    if task.done_at is None:
        task.done_at = timezone.now()
        task.save(update_fields=["done_at"])
        ProductEvent.objects.create(booking_id=task.booking_id, name=ProductEvent.Name.CLEANING_COMPLETED)
    return task


@transaction.atomic
def finish_cleaning_as_owner(user_id, reference):
    _, booking = lock_owner_booking(user_id, reference)
    task = CleaningTask.objects.select_for_update().get(booking=booking)
    return finish_cleaning(task)


@transaction.atomic
def finish_cleaning_in_telegram(task_id, chat_id):
    task = CleaningTask.objects.select_for_update(of=("self",)).get(
        pk=task_id, cleaner__telegram_chat_id=chat_id, cleaner__role=Membership.Role.CLEANER,
        cleaner__user__is_active=True, cleaner__organization_id=F("booking__cottage__organization_id"),
    )
    return finish_cleaning(task)
