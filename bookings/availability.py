from datetime import timedelta
from itertools import chain

from django.utils import timezone

from .models import Booking, CottageBlock
from .services import active_blocks, blocking_bookings

AVAILABILITY_DAYS = 366


def _taken(cottage_ids, today, exclude_booking=None):
    """Yield (cottage_id, night) for every night a confirmed stay, a live hold or an owner block covers."""
    until = today + timedelta(days=AVAILABILITY_DAYS)
    stays = blocking_bookings(
        Booking.objects.filter(cottage_id__in=cottage_ids).exclude(pk=exclude_booking),
        check_in=today, check_out=until, now=timezone.now(),
    ).values_list("cottage_id", "check_in", "check_out")
    blocks = active_blocks(
        CottageBlock.objects.filter(cottage_id__in=cottage_ids), check_in=today, check_out=until,
    ).values_list("cottage_id", "check_in", "check_out")
    for cottage_id, check_in, check_out in chain(stays, blocks):
        night = max(today, check_in)
        while night < min(until, check_out):
            yield cottage_id, night
            night += timedelta(days=1)


def busy_nights(cottage, today, exclude_booking=None):
    """Taken nights for a date picker. Only dates leave the server, never who booked them.

    Moving a booking passes it as exclude_booking, so its own nights stay free to pick.
    """
    nights = sorted({night for _cottage, night in _taken([cottage.pk], today, exclude_booking)})
    return {
        "busy": [night.isoformat() for night in nights],
        "until": (today + timedelta(days=AVAILABILITY_DAYS)).isoformat(),
    }


def busy_nights_by_cottage(cottages, today, field="cottage", limit=60):
    """Taken nights per cottage for owner forms, so the picker follows the chosen cottage."""
    ids = list(cottages.values_list("pk", flat=True)[:limit])
    nights = {str(pk): set() for pk in ids}
    for cottage_id, night in _taken(ids, today):
        nights[str(cottage_id)].add(night)
    return {"field": field, "sets": {pk: [night.isoformat() for night in sorted(days)] for pk, days in nights.items()}}


def free_weekends(availability, today, count=3, weeks=10):
    """The next weekends (Friday in, Sunday out) with both nights free, for one-tap date chips."""
    busy = set(availability["busy"])
    friday = today + timedelta(days=(4 - today.weekday()) % 7)
    found = []
    for _week in range(weeks):
        saturday = friday + timedelta(days=1)
        if friday.isoformat() not in busy and saturday.isoformat() not in busy:
            found.append((friday, friday + timedelta(days=2)))
            if len(found) == count:
                break
        friday += timedelta(days=7)
    return found


def range_free(availability, today, check_in, check_out, max_nights=30):
    """True when a guest could still ask for these dates: in the future, a sane length and no taken night."""
    if check_in is None or check_out is None or not today <= check_in < check_out:
        return False
    if (check_out - check_in).days > max_nights or check_out.isoformat() > availability["until"]:
        return False
    busy = set(availability["busy"])
    night = check_in
    while night < check_out:
        if night.isoformat() in busy:
            return False
        night += timedelta(days=1)
    return True
