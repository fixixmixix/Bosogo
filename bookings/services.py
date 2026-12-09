from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import Booking, Cottage


HOLD_DURATION = timedelta(minutes=30)


class BookingRejected(Exception):
    pass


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


@transaction.atomic
def reserve(cottage_id, *, check_in, check_out, guest_name, guest_phone, request_key):
    cottage = Cottage.objects.select_for_update().get(pk=cottage_id, is_published=True)

    previous = Booking.objects.filter(cottage=cottage, request_key=request_key).first()
    if previous:
        submitted = (check_in, check_out, guest_name, guest_phone)
        original = (previous.check_in, previous.check_out, previous.guest_name, previous.guest_phone)
        if submitted == original:
            return previous
        raise BookingRejected("Эта форма уже отправлена. Обновите страницу для новой заявки.")

    now = timezone.now()
    if check_in < timezone.localdate(now) or check_out <= check_in:
        raise BookingRejected("Укажите будущие даты или заезд сегодня и более поздний выезд.")

    overlap = (
        Booking.objects.filter(
            cottage=cottage, check_in__lt=check_out, check_out__gt=check_in
        )
        .filter(
            Q(status=Booking.Status.CONFIRMED)
            | Q(status=Booking.Status.HOLD, hold_expires_at__gt=now)
        )
        .exists()
    )
    if overlap:
        raise BookingRejected("Часть выбранных дат уже занята. Выберите другие даты.")

    return Booking.objects.create(
        cottage=cottage,
        request_key=request_key,
        guest_name=guest_name,
        guest_phone=guest_phone,
        check_in=check_in,
        check_out=check_out,
        total_price=stay_price(cottage, check_in, check_out),
        hold_expires_at=now + HOLD_DURATION,
    )
