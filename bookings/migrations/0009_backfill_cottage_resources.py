from datetime import datetime, time
from zoneinfo import ZoneInfo

from django.db import migrations
from django.utils import timezone


def backfill(apps, schema_editor):
    Resource = apps.get_model("bookings", "Resource")
    Reservation = apps.get_model("bookings", "ResourceReservation")
    Promise = apps.get_model("bookings", "Promise")
    Booking = apps.get_model("bookings", "Booking")
    Cottage = apps.get_model("bookings", "Cottage")
    CottageBlock = apps.get_model("bookings", "CottageBlock")
    db = schema_editor.connection.alias
    local = ZoneInfo("Asia/Bishkek")
    now = timezone.now()

    def at(day, hour=0):
        return datetime.combine(day, time(hour), tzinfo=local)

    for cottage in Cottage.objects.using(db).iterator():
        room, _ = Resource.objects.using(db).get_or_create(
            cottage_id=cottage.pk, defaults={"organization_id": cottage.organization_id,
                                           "kind": "cottage", "name": cottage.name},
        )
        slots, promises = [], []
        existing = Reservation.objects.using(db).filter(resource_id=room.pk)
        existing_bookings = set(existing.exclude(booking_id=None).values_list("booking_id", flat=True))
        existing_blocks = set(existing.exclude(cottage_block_id=None).values_list("cottage_block_id", flat=True))
        existing_promises = set(Promise.objects.using(db).filter(
            booking__cottage_id=cottage.pk,
        ).values_list("booking_id", "kind"))
        for booking in Booking.objects.using(db).filter(
            cottage_id=cottage.pk, status__in=["hold", "confirmed"],
        ).iterator():
            held = booking.status == "hold"
            if held and booking.hold_expires_at <= now:
                continue
            if booking.pk not in existing_bookings:
                slots.append(Reservation(
                    resource_id=room.pk, booking_id=booking.pk, source="booking",
                    start_at=at(booking.check_in), end_at=at(booking.check_out),
                    status="held" if held else "confirmed",
                    hold_expires_at=booking.hold_expires_at if held else None,
                ))
            for kind, title in (("access", "Доступ в домик"), ("cleanliness", "Чистота")):
                if (booking.pk, kind) not in existing_promises:
                    promises.append(Promise(
                        booking_id=booking.pk, title=title, kind=kind, due_at=at(booking.check_in, 14),
                    ))
        for block in CottageBlock.objects.using(db).filter(
            cottage_id=cottage.pk, reopened_at__isnull=True,
        ).iterator():
            if block.pk in existing_blocks:
                continue
            slots.append(Reservation(
                resource_id=room.pk, cottage_block_id=block.pk, source="manual_block",
                start_at=at(block.check_in), end_at=at(block.check_out), status="confirmed",
            ))
        Reservation.objects.using(db).bulk_create(slots)
        Promise.objects.using(db).bulk_create(promises)
        Promise.resources.through.objects.using(db).bulk_create([
            Promise.resources.through(promise_id=row.pk, resource_id=room.pk) for row in promises
        ])


class Migration(migrations.Migration):
    dependencies = [("bookings", "0008_booking_guest_count_booking_planned_cleaning_start_and_more")]
    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
