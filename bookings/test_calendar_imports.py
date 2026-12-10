from datetime import date, timedelta
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .calendar_network import CalendarDownloadError, SYNC_INTERVAL_MINUTES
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

    def serialize_calendar(self, events):
        lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Test//iCal//EN"]
        for number, fields in enumerate(events):
            lines.extend([
                "BEGIN:VEVENT", f"UID:calendar-{number}@example.test", "DTSTAMP:20260101T000000Z",
                *fields, "SUMMARY:Private note", "END:VEVENT",
            ])
        lines.extend(["END:VCALENDAR", ""])
        return "\r\n".join(lines).encode()

    def calendar_file(self, *spans, extra=""):
        events = []
        for start, end in spans:
            fields = [f"DTSTART;VALUE=DATE:{self.day(start):%Y%m%d}"]
            if end is not None:
                fields.append(f"DTEND;VALUE=DATE:{self.day(end):%Y%m%d}")
            if extra:
                fields.append(extra)
            events.append(fields)
        return self.serialize_calendar(events)

    def preview(self, *spans, extra=""):
        return self.preview_file(self.calendar_file(*spans, extra=extra))

    def preview_file(self, content):
        return self.client.post(self.url, {
            "action": "preview", "calendar": SimpleUploadedFile("busy.ics", content),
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
            self.preview((4, 5), extra="RRULE:FREQ=DAILY"), "число повторений, либо дату окончания", status_code=400,
        )
        empty = self.preview()
        self.assertContains(empty, "Открыть ранее загруженные периоды")
        self.client.force_login(self.other)
        self.assertEqual(self.apply(empty.context["preview"]).status_code, 404)
        imported.refresh_from_db()
        self.assertIsNone(imported.reopened_at)

    def test_timed_events_use_bishkek_nights_for_utc_local_and_zoned_times(self):
        content = self.serialize_calendar([
            (f"DTSTART:{self.day(2):%Y%m%d}T080000Z", f"DTEND:{self.day(4):%Y%m%d}T060000Z"),
            (f"DTSTART:{self.day(6):%Y%m%d}T110000", f"DTEND:{self.day(6):%Y%m%d}T120000"),
            (f"DTSTART;TZID=Europe/Istanbul:{self.day(8):%Y%m%d}T110000",
             f"DTEND;TZID=Europe/Istanbul:{self.day(9):%Y%m%d}T090000"),
            (f"DTSTART:{self.day(10):%Y%m%d}T123000", f"DTEND:{self.day(10):%Y%m%d}T140000"),
        ])
        result = self.preview_file(content)
        self.assertContains(result, "Закрыть периоды")
        self.assertRedirects(self.apply(result.context["preview"]), self.url)
        self.assertEqual(
            list(CottageBlock.objects.order_by("check_in").values_list("check_in", "check_out")),
            [(self.day(start), self.day(end)) for start, end in ((2, 4), (5, 6), (8, 9), (10, 11))],
        )
        self.assertEqual(self.book(4, 5).status, Booking.Status.HOLD)
        self.assertEqual(self.book(9, 10).status, Booking.Status.HOLD)

    def test_invalid_timed_events_do_not_create_a_preview(self):
        day = self.day(2).strftime("%Y%m%d")
        for start, end in (
            (f"DTSTART:{day}T140000", f"DTEND;VALUE=DATE:{day}"),
            (f"DTSTART:{day}T140000", f"DTEND:{day}T135900"),
            (f"DTSTART;TZID=Unknown/Nowhere:{day}T140000", f"DTEND:{day}T160000"),
            (f"DTSTART:{day}T140000", "DURATION:PT2H"),
        ):
            with self.subTest(start=start, end=end):
                response = self.preview_file(self.serialize_calendar([(start, end)]))
                self.assertEqual(response.status_code, 400)
                self.assertFalse(response.context["preview"])
        self.assertFalse(CottageBlock.objects.exists())

    def test_finite_all_day_series_respects_start_duration_until_and_exclusions(self):
        monday = (7 - self.today.weekday()) % 7 + 7
        first = self.day(monday)
        wednesday = first + timedelta(days=2)
        daily_start = first + timedelta(days=33)
        daily_end = daily_start + timedelta(days=2)
        daily_until = daily_start + timedelta(days=6)
        content = self.serialize_calendar([
            (
                f"DTSTART;VALUE=DATE:{first:%Y%m%d}", "RRULE:FREQ=WEEKLY;BYDAY=MO,WE;INTERVAL=2;COUNT=5",
                f"EXDATE;VALUE=DATE:{wednesday:%Y%m%d}",
            ),
            (
                f"DTSTART;VALUE=DATE:{daily_start:%Y%m%d}", f"DTEND;VALUE=DATE:{daily_end:%Y%m%d}",
                f"RRULE:FREQ=DAILY;INTERVAL=3;UNTIL={daily_until:%Y%m%d}",
            ),
        ])
        result = self.preview_file(content)
        self.assertContains(result, "Закрыть периоды")
        self.assertRedirects(self.apply(result.context["preview"]), self.url)
        base = [(first + timedelta(days=offset), first + timedelta(days=offset + 1)) for offset in (0, 14, 16, 28)]
        daily = [(daily_start + timedelta(days=offset), daily_end + timedelta(days=offset)) for offset in (0, 3, 6)]
        self.assertEqual(list(CottageBlock.objects.order_by("check_in").values_list("check_in", "check_out")),
                         base + daily)
        self.assertEqual(self.book(monday + 2, monday + 3).status, Booking.Status.HOLD)

    def test_monthly_series_skip_missing_dates_and_preserve_end_of_month(self):
        year = self.today.year + 1
        content = self.serialize_calendar([
            (
                f"DTSTART;VALUE=DATE:{year}0131", "RRULE:FREQ=MONTHLY;COUNT=4",
                f"EXDATE;VALUE=DATE:{year}0531",
            ),
            (
                f"DTSTART;VALUE=DATE:{year}0930",
                f"RRULE:FREQ=MONTHLY;BYMONTHDAY=-1;INTERVAL=2;UNTIL={year + 1}0131",
            ),
        ])
        preview = self.preview_file(content)
        self.assertContains(preview, "Закрыть периоды")
        self.assertRedirects(self.apply(preview.context["preview"]), self.url)
        expected = [
            date(year, 1, 31), date(year, 3, 31), date(year, 7, 31),
            date(year, 9, 30), date(year, 11, 30), date(year + 1, 1, 31),
        ]
        self.assertEqual(
            list(CottageBlock.objects.order_by("check_in").values_list("check_in", "check_out")),
            [(start, start + timedelta(days=1)) for start in expected],
        )
        excluded = date(year, 5, 31)
        booking = self.book((excluded - self.today).days, (excluded - self.today).days + 1)
        self.assertEqual(booking.status, Booking.Status.HOLD)
        conflict = self.preview_file(self.serialize_calendar([
            (f"DTSTART;VALUE=DATE:{year}0531", "RRULE:FREQ=MONTHLY;BYMONTHDAY=31;COUNT=2"),
        ]))
        self.assertContains(conflict, "пересекаются с бронями или активными резервами")
        self.assertFalse(conflict.context.get("preview"))
        self.assertEqual(CottageBlock.objects.count(), len(expected))

    def test_monthly_ordinal_weekdays_keep_exclusions_and_recheck_booking_conflicts(self):
        year = self.today.year + 1

        def first_saturday(month):
            first = date(year, month, 1)
            return first + timedelta(days=(5 - first.weekday()) % 7)

        def last_monday(month):
            last = date(year, month + 1, 1) - timedelta(days=1)
            return last - timedelta(days=last.weekday())

        start = first_saturday(1)
        excluded = first_saturday(2)
        rule = "RRULE:FREQ=MONTHLY;COUNT=6;BYDAY=1SA,-1MO"
        content = self.serialize_calendar([
            (f"DTSTART;VALUE=DATE:{start:%Y%m%d}", rule, f"EXDATE;VALUE=DATE:{excluded:%Y%m%d}"),
        ])
        preview = self.preview_file(content)
        self.assertContains(preview, "Закрыть периоды")
        self.assertRedirects(self.apply(preview.context["preview"]), self.url)
        expected = [start, last_monday(1), last_monday(2), first_saturday(3), last_monday(3)]
        self.assertEqual(list(CottageBlock.objects.order_by("check_in").values_list("check_in", flat=True)), expected)

        replacement = self.preview_file(self.serialize_calendar([(f"DTSTART;VALUE=DATE:{start:%Y%m%d}", rule)]))
        self.assertContains(replacement, "Закрыть периоды")
        excluded_offset = (excluded - self.today).days
        booking = self.book(excluded_offset, excluded_offset + 1)
        self.assertContains(self.apply(replacement.context["preview"]), "Занятость изменилась", status_code=409)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.HOLD)
        self.assertEqual(
            list(CottageBlock.objects.filter(reopened_at__isnull=True).order_by("check_in")
                 .values_list("check_in", flat=True)), expected,
        )

    def test_invalid_monthly_series_cannot_replace_existing_import(self):
        initial = self.preview((2, 3))
        self.assertRedirects(self.apply(initial.context["preview"]), self.url)
        for rule in (
            "FREQ=MONTHLY",
            "FREQ=MONTHLY;COUNT=2;BYMONTHDAY=0",
            "FREQ=MONTHLY;COUNT=2;BYMONTHDAY=32",
            "FREQ=MONTHLY;COUNT=2;BYMONTHDAY=2",
            "FREQ=MONTHLY;COUNT=2;BYDAY=MO",
            "FREQ=MONTHLY;COUNT=2;BYDAY=6MO",
            "FREQ=MONTHLY;COUNT=2;BYDAY=2MO",
            "FREQ=MONTHLY;COUNT=2;BYDAY=1MO;BYMONTHDAY=1",
            "FREQ=WEEKLY;COUNT=2;BYMONTHDAY=1",
            "FREQ=MONTHLY;COUNT=1001",
        ):
            with self.subTest(rule=rule):
                event = (f"DTSTART;VALUE=DATE:{self.today.year + 1}0101", f"RRULE:{rule}")
                preview = self.preview_file(self.serialize_calendar([event]))
                self.assertEqual(preview.status_code, 400)
                self.assertFalse(preview.context.get("preview"))
        self.assertIsNone(CottageBlock.objects.get().reopened_at)

    def test_oversized_and_overridden_series_are_rejected_as_a_whole(self):
        result = self.preview_file(self.serialize_calendar([
            (f"DTSTART;VALUE=DATE:{self.day(2):%Y%m%d}", "RRULE:FREQ=DAILY;COUNT=1000"),
            (f"DTSTART;VALUE=DATE:{self.day(5):%Y%m%d}",),
        ]))
        self.assertContains(result, "не больше 1000", status_code=400)
        day = self.day(4).strftime("%Y%m%d")
        override = self.preview_file(self.serialize_calendar([
            (f"DTSTART;VALUE=DATE:{day}", f"RECURRENCE-ID;VALUE=DATE:{day}", "STATUS:CANCELLED"),
        ]))
        self.assertContains(override, "Отдельные изменения событий серии", status_code=400)
        self.assertFalse(CottageBlock.objects.exists())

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

        timed = self.serialize_calendar([
            (f"DTSTART:{self.day(5):%Y%m%d}T140000", f"DTEND:{self.day(7):%Y%m%d}T120000"),
        ])
        with patch("bookings.calendar_sync.download_calendar", return_value=timed) as download:
            check_due_source()
            call_command("sync_ical_calendars", stdout=StringIO())
            download.assert_called_once_with(source.url)
        self.assertEqual(source.state, state.SYNCED)
        last_success = source.last_success_at
        active = CottageBlock.objects.filter(imported_from_ical=True, reopened_at__isnull=True)
        self.assertEqual(list(active.values_list("check_in", "check_out")), [(self.day(5), self.day(7))])

        self.book(8, 9)
        series = self.calendar_file((6, None), extra="RRULE:FREQ=DAILY;INTERVAL=2;COUNT=2")
        with patch("bookings.calendar_sync.download_calendar", return_value=series):
            check_due_source()
        self.assertEqual(source.state, state.CONFLICT)
        self.assertEqual(source.last_success_at, last_success)
        self.assertEqual(source.conflict_spans, [[self.day(8).isoformat(), self.day(9).isoformat()]])
        self.assertContains(self.client.get(self.url), f"{self.day(8):%d.%m.%Y} — {self.day(9):%d.%m.%Y}")

        with patch("bookings.calendar_sync.download_calendar", side_effect=CalendarDownloadError):
            check_due_source()
        self.assertEqual(source.state, state.UNAVAILABLE)
        self.assertEqual(source.conflict_spans, [])
        self.assertNotContains(self.client.get(self.url), "Конфликтующие периоды")
        self.assertEqual(source.last_success_at, last_success)
        self.assertEqual(list(active.values_list("check_in", "check_out")), [(self.day(5), self.day(7))])

    def test_owner_can_refresh_a_connected_calendar_without_waiting_for_the_worker(self):
        self.assertRedirects(self.apply(self.preview_source((2, 4))), self.url)
        url = reverse("owner_cottage_calendar_refresh", args=[self.cottage.pk])
        self.assertContains(self.client.get(self.url), "Обновить сейчас")
        self.assertEqual(self.client.get(url).status_code, 405)
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(url).status_code, 404)
        Membership.objects.create(organization=self.cottage.organization, user=self.other, role=Membership.Role.OWNER)

        source = CottageCalendarSource.objects.get()
        now = source.last_attempt_at + timedelta(minutes=2)
        with (
            patch("bookings.calendar_sync.download_calendar", return_value=self.calendar_file((5, 7))) as download,
            patch("django.utils.timezone.now", return_value=now),
        ):
            self.assertContains(self.client.post(url, follow=True), "Календарь обновлён.")
            self.assertContains(self.client.post(url, follow=True), "Подождите минуту")
            call_command("sync_ical_calendars", stdout=StringIO())
            download.assert_called_once_with(source.url)

        source.refresh_from_db()
        self.assertEqual(source.last_success_at, now)
        self.assertEqual(source.next_sync_at, now + timedelta(minutes=SYNC_INTERVAL_MINUTES))
        active = CottageBlock.objects.get(reopened_at__isnull=True)
        self.assertEqual((active.check_in, active.check_out), (self.day(5), self.day(7)))
        self.assertEqual(ResourceReservation.objects.get(cottage_block=active).actor_id, self.other.pk)

    def test_manual_refresh_reports_conflict_and_keeps_current_dates(self):
        self.assertRedirects(self.apply(self.preview_source((2, 4))), self.url)
        source = CottageCalendarSource.objects.get()
        last_success = source.last_success_at
        now = source.last_attempt_at + timedelta(minutes=2)
        self.book(6, 7)
        url = reverse("owner_cottage_calendar_refresh", args=[self.cottage.pk])
        with (
            patch("bookings.calendar_sync.download_calendar", return_value=self.calendar_file((6, 8))),
            patch("django.utils.timezone.now", return_value=now),
        ):
            response = self.client.post(url, follow=True)
            self.assertContains(response, "Текущая занятость сохранена.")
            self.assertContains(response, f"{self.day(6):%d.%m.%Y} — {self.day(7):%d.%m.%Y}")
        source.refresh_from_db()
        self.assertEqual(source.state, CottageCalendarSource.State.CONFLICT)
        self.assertEqual(source.last_success_at, last_success)
        active = CottageBlock.objects.get(reopened_at__isnull=True)
        self.assertEqual((active.check_in, active.check_out), (self.day(2), self.day(4)))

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
