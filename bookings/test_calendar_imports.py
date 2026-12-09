from datetime import timedelta
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .calendar_network import CalendarDownloadError
from .models import Booking, Cottage, CottageBlock, CottageCalendarSource, Membership, Organization, ResourceReservation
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

    def calendar_file(self, *spans, extra=""):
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
        return "\r\n".join(lines).encode()

    def preview(self, *spans, extra=""):
        return self.client.post(self.url, {
            "action": "preview", "calendar": SimpleUploadedFile("busy.ics", self.calendar_file(*spans, extra=extra)),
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

    def preview_source(self, *spans):
        source_url = "https://calendar.example.test/busy.ics?key=private-token"
        with patch("bookings.calendar_imports.download_calendar", return_value=self.calendar_file(*spans)) as download:
            response = self.client.post(self.url, {"action": "preview-url", "url": source_url})
        download.assert_called_once_with(source_url)
        self.assertContains(response, "Подключить автообновление")
        return response.context["preview"]

    def test_url_requires_confirmation_and_disconnect_keeps_busy_dates(self):
        token = self.preview_source((2, 4))
        self.assertFalse(CottageCalendarSource.objects.exists())
        self.assertFalse(CottageBlock.objects.exists())
        self.client.force_login(self.other)
        self.assertEqual(self.apply(token).status_code, 404)
        self.client.force_login(self.owner)
        self.assertRedirects(self.apply(token), self.url)
        self.assertRedirects(self.apply(token), self.url)
        self.assertEqual(CottageCalendarSource.objects.count(), 1)
        self.assertEqual(CottageBlock.objects.count(), 1)
        self.assertNotContains(self.client.get(self.url), "private-token")
        self.assertEqual(self.preview((5, 7)).status_code, 409)
        self.assertRedirects(self.client.post(self.url, {"action": "disconnect"}), self.url)
        self.assertFalse(CottageCalendarSource.objects.exists())
        self.assertEqual(CottageBlock.objects.filter(reopened_at__isnull=True).count(), 1)

    def test_worker_refreshes_and_preserves_last_success_on_conflict_or_download_error(self):
        self.assertRedirects(self.apply(self.preview_source((2, 4))), self.url)
        source = CottageCalendarSource.objects.get()
        state = CottageCalendarSource.State

        def check_due_source():
            CottageCalendarSource.objects.filter(pk=source.pk).update(next_sync_at=timezone.now())
            call_command("sync_ical_calendars", stdout=StringIO())
            source.refresh_from_db()

        with patch("bookings.calendar_sync.download_calendar", return_value=self.calendar_file((5, 7))) as download:
            check_due_source()
            call_command("sync_ical_calendars", stdout=StringIO())
            download.assert_called_once_with(source.url)
        self.assertEqual(source.state, state.SYNCED)
        last_success = source.last_success_at
        active = CottageBlock.objects.filter(imported_from_ical=True, reopened_at__isnull=True)
        self.assertEqual(list(active.values_list("check_in", "check_out")), [(self.day(5), self.day(7))])

        self.book(8, 9)
        with patch("bookings.calendar_sync.download_calendar", return_value=self.calendar_file((8, 10))):
            check_due_source()
        self.assertEqual(source.state, state.CONFLICT)
        self.assertEqual(source.last_success_at, last_success)

        with patch("bookings.calendar_sync.download_calendar", side_effect=CalendarDownloadError):
            check_due_source()
        self.assertEqual(source.state, state.UNAVAILABLE)
        self.assertEqual(source.last_success_at, last_success)
        self.assertEqual(list(active.values_list("check_in", "check_out")), [(self.day(5), self.day(7))])

    def test_worker_stops_when_configuring_owner_loses_access(self):
        self.assertRedirects(self.apply(self.preview_source((2, 4))), self.url)
        Membership.objects.filter(user=self.owner).delete()
        CottageCalendarSource.objects.update(next_sync_at=timezone.now())
        with patch("bookings.calendar_sync.download_calendar") as download:
            call_command("sync_ical_calendars", stdout=StringIO())
        download.assert_not_called()
        source = CottageCalendarSource.objects.get()
        self.assertIsNone(source.next_sync_at)
        self.assertEqual(source.state, CottageCalendarSource.State.REVOKED)
        self.assertEqual(CottageBlock.objects.filter(reopened_at__isnull=True).count(), 1)
