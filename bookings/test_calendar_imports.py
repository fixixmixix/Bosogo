from datetime import timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import Booking, Cottage, CottageBlock, Membership, Organization, ResourceReservation
from .services import BookingRejected, block_dates, reserve


class CalendarImportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        org = Organization.objects.create(name="Импорт", slug="ical-import")
        other_org = Organization.objects.create(name="Другой владелец", slug="ical-import-others")
        cls.owner = get_user_model().objects.create_user(username="ical-import-owner")
        cls.other = get_user_model().objects.create_user(username="ical-import-other")
        Membership.objects.create(organization=org, user=cls.owner, role=Membership.Role.OWNER)
        Membership.objects.create(organization=other_org, user=cls.other, role=Membership.Role.OWNER)
        cls.cottage = Cottage.objects.create(
            organization=org, name="Домик", slug="import-cottage", location="Демо",
            weekday_price=5100, weekend_price=5600, is_published=True,
        )

    def setUp(self):
        self.client.force_login(self.owner)
        self.today = timezone.localdate()
        self.url = reverse("owner_cottage_ical_import", args=[self.cottage.pk])

    def day(self, days):
        return self.today + timedelta(days=days)

    def preview(self, *spans, extra=""):
        lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Test//iCal//EN"]
        for number, (start, end) in enumerate(spans):
            lines.extend([
                "BEGIN:VEVENT", f"UID:calendar-{number}@example.test", "DTSTAMP:20260101T000000Z",
                f"DTSTART;VALUE=DATE:{self.day(start):%Y%m%d}",
            ])
            if end is not None:
                lines.append(f"DTEND;VALUE=DATE:{self.day(end):%Y%m%d}")
            if extra:
                lines.append(extra)
            lines.extend(["SUMMARY:Private note", "END:VEVENT"])
        lines.extend(["END:VCALENDAR", ""])
        return self.client.post(self.url, {
            "action": "preview", "calendar": SimpleUploadedFile("busy.ics", "\r\n".join(lines).encode()),
        })

    def apply(self, token):
        return self.client.post(self.url, {"action": "apply", "preview": token})

    def book(self, start, end):
        return reserve(
            self.cottage.pk, check_in=self.day(start), check_out=self.day(end),
            guest_name="Гость", guest_phone="+996555000000", request_key=uuid4(),
        )

    def test_apply_is_idempotent_and_keeps_manual_blocks(self):
        manual = block_dates(
            self.owner.pk, self.cottage, check_in=self.day(3), check_out=self.day(5), reason=CottageBlock.Reason.PERSONAL,
        )
        preview = self.preview((2, 4), (4, 7))
        self.assertContains(preview, "Закрыть периоды")
        self.assertNotContains(preview, "Private note")
        self.assertEqual(CottageBlock.objects.count(), 1)
        token = preview.context["preview"]
        self.assertRedirects(self.apply(token), self.url)
        self.assertRedirects(self.apply(token), self.url)
        imported = CottageBlock.objects.filter(imported_from_ical=True, reopened_at__isnull=True)
        self.assertEqual(list(imported.order_by("check_in").values_list("check_in", "check_out")),
                         [(self.day(2), self.day(3)), (self.day(5), self.day(7))])
        self.assertEqual(ResourceReservation.objects.filter(status="confirmed").count(), 3)
        with self.assertRaisesMessage(BookingRejected, "закрыл"):
            self.book(6, 7)
        self.assertEqual(self.book(7, 8).status, Booking.Status.HOLD)
        Booking.objects.filter(status=Booking.Status.HOLD).update(hold_expires_at=timezone.now() - timedelta(seconds=1))

        second = self.preview((5, 8))
        self.assertContains(second, "Открыть ранее загруженные периоды")
        self.assertRedirects(self.apply(second.context["preview"]), self.url)
        self.assertEqual(list(imported.values_list("check_in", "check_out")), [(self.day(5), self.day(8))])
        manual.refresh_from_db()
        self.assertIsNone(manual.reopened_at)
        self.assertEqual(ResourceReservation.objects.filter(status="cancelled").count(), 2)
        self.assertEqual(self.client.post(reverse("owner_reopen_block", args=[imported.get().pk])).status_code, 404)

    def test_new_reserve_between_preview_and_apply_stops_entire_import(self):
        preview = self.preview((2, 3), (5, 6))
        self.book(5, 6)
        self.assertContains(self.apply(preview.context["preview"]), "Занятость изменилась", status_code=409)
        self.assertFalse(CottageBlock.objects.exists())
        self.assertContains(self.preview((5, 6)), "пересекаются с бронями или активными резервами")

    def test_invalid_events_and_other_owners_cannot_replace_previous_import(self):
        good = self.preview((3, None))
        self.assertRedirects(self.apply(good.context["preview"]), self.url)
        imported = CottageBlock.objects.get()
        self.assertEqual(imported.check_out, self.day(4))
        self.assertContains(
            self.preview((4, 5), extra="RRULE:FREQ=DAILY;COUNT=2"), "без повторяющихся событий", status_code=400,
        )
        empty = self.preview()
        self.assertContains(empty, "Открыть ранее загруженные периоды")
        self.client.force_login(self.other)
        self.assertEqual(self.apply(empty.context["preview"]).status_code, 404)
        imported.refresh_from_db()
        self.assertIsNone(imported.reopened_at)
