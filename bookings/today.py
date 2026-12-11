"""What happens today at the cottages a person manages: arrivals, departures, stays and open reserves."""
from dataclasses import dataclass, field

from django.db.models import Q
from django.utils import timezone

from .models import Booking


@dataclass
class TodaySummary:
    day: object
    arrivals: list = field(default_factory=list)
    departures: list = field(default_factory=list)
    staying: list = field(default_factory=list)
    holds: list = field(default_factory=list)

    @property
    def empty(self):
        return not (self.arrivals or self.departures or self.staying or self.holds)


def today_summary(bookings, now=None):
    """Split the given bookings into today's groups; cancelled stays and expired reserves are left out."""
    now = now or timezone.now()
    day = timezone.localdate(now)
    summary = TodaySummary(day=day)
    current = bookings.filter(
        Q(status=Booking.Status.CONFIRMED, check_in__lte=day, check_out__gte=day)
        | Q(status=Booking.Status.HOLD, hold_expires_at__gt=now),
    ).select_related("cottage").order_by("check_in", "cottage__name", "pk")
    for booking in current:
        if booking.status == Booking.Status.HOLD:
            summary.holds.append(booking)
        elif booking.check_in == day:
            summary.arrivals.append(booking)
        elif booking.check_out == day:
            summary.departures.append(booking)
        else:
            summary.staying.append(booking)
    return summary
