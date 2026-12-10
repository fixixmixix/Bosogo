from datetime import timedelta
from urllib.parse import urlsplit
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from .models import Booking, BookingDateChange, Cottage, CottageBlock, Incident, Membership, Organization, Resource
from .promises import local_time


class CalendarFeedTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.organization = Organization.objects.create(name="Календарь", slug="calendar-feed")
        other = Organization.objects.create(name="Другой владелец", slug="calendar-other")
        users = get_user_model()
        cls.owner = users.objects.create_user(username="feed-owner")
        cls.outsider = users.objects.create_user(username="feed-outsider")
        cls.manager = users.objects.create_user(username="feed-manager")
        Membership.objects.create(organization=cls.organization, user=cls.owner, role=Membership.Role.OWNER)
        Membership.objects.create(organization=other, user=cls.outsider, role=Membership.Role.OWNER)
        Membership.objects.create(organization=cls.organization, user=cls.manager, role=Membership.Role.MANAGER)
        cls.cottage = Cottage.objects.create(
            organization=cls.organization, name="Тестовый домик", slug="ical-cottage", location="Демо",
            weekday_price=5000, weekend_price=5000,
        )

    def setUp(self):
        self.today = timezone.localdate()
        self.settings_url = reverse("owner_cottage_calendar_feed", args=[self.cottage.pk])
        self.client.force_login(self.owner)
        self.guest = Client()

    def enable(self):
        self.assertRedirects(self.client.post(self.settings_url, {"action": "enable"}), self.settings_url)
        return urlsplit(self.client.get(self.settings_url).context["url"]).path

    def booking(self, start_offset, status):
        start = self.today + timedelta(days=start_offset)
        return Booking.objects.create(
            cottage=self.cottage, check_in=start, check_out=start + timedelta(days=1),
            guest_name="Не публиковать имя", guest_phone="+996555123456", total_price=77339,
            request_key=uuid4(), hold_expires_at=timezone.now() + timedelta(minutes=15), status=status,
        )

    def test_link_can_be_rotated_and_revoked_only_by_organization_owner(self):
        self.assertContains(self.client.get(self.settings_url), "Создать ссылку iCal")
        first = self.enable()
        self.assertEqual(self.enable(), first)
        for user in (self.outsider, self.manager):
            self.client.force_login(user)
            self.assertEqual(self.client.get(self.settings_url).status_code, 404)
            self.assertEqual(self.client.post(self.settings_url, {"action": "revoke"}).status_code, 404)
        self.assertEqual(self.guest.get(first).status_code, 200)
        self.assertEqual(self.guest.get(first.replace(".ics", "x.ics")).status_code, 404)

        self.client.force_login(self.owner)
        self.assertRedirects(self.client.post(self.settings_url, {"action": "rotate"}), self.settings_url)
        second = urlsplit(self.client.get(self.settings_url).context["url"]).path
        self.assertEqual(self.guest.get(first).status_code, 404)
        self.assertEqual(self.guest.head(second).status_code, 200)
        self.assertEqual(self.guest.post(second, {}).status_code, 405)
        self.assertRedirects(self.client.post(self.settings_url, {"action": "revoke"}), self.settings_url)
        self.assertEqual(self.guest.get(second).status_code, 404)

    def test_only_active_overnight_occupancy_is_exported_without_booking_details(self):
        url = self.enable()
        confirmed = self.booking(2, Booking.Status.CONFIRMED)
        self.booking(5, Booking.Status.HOLD)
        self.booking(7, Booking.Status.CANCELLED)
        self.booking(-4, Booking.Status.CONFIRMED)
        closure = CottageBlock.objects.create(
            cottage=self.cottage, check_in=self.today + timedelta(days=9), check_out=self.today + timedelta(days=10),
            reason=CottageBlock.Reason.MAINTENANCE,
        )
        response = self.guest.get(url)
        content = response.content.decode()
        self.assertEqual(response["Content-Type"], "text/calendar; charset=utf-8")
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response["X-Robots-Tag"], "noindex, nofollow")
        self.assertTrue(content.startswith("BEGIN:VCALENDAR\r\n"))
        self.assertTrue(content.endswith("END:VCALENDAR\r\n"))
        self.assertEqual(content.count("BEGIN:VEVENT"), 2)
        self.assertIn(f"DTSTART;VALUE=DATE:{confirmed.check_in:%Y%m%d}", content)
        self.assertIn(f"DTEND;VALUE=DATE:{confirmed.check_out:%Y%m%d}", content)
        for private in (confirmed.guest_name, confirmed.guest_phone, str(confirmed.reference), "77339"):
            self.assertNotIn(private, content)

        old_uid = next(line for line in content.splitlines() if line.startswith("UID:"))
        start, end = confirmed.check_in + timedelta(days=1), confirmed.check_out + timedelta(days=1)
        BookingDateChange.objects.create(
            booking=confirmed, changed_by=self.owner, old_check_in=confirmed.check_in,
            old_check_out=confirmed.check_out, old_total=confirmed.total_price,
            new_check_in=start, new_check_out=end, new_total=confirmed.total_price,
        )
        Booking.objects.filter(pk=confirmed.pk).update(check_in=start, check_out=end)
        CottageBlock.objects.filter(pk=closure.pk).update(reopened_at=timezone.now())
        updated = self.guest.get(url).content.decode()
        self.assertEqual(updated.count("BEGIN:VEVENT"), 1)
        self.assertIn(old_uid, updated)
        self.assertIn("SEQUENCE:1", updated)
        self.assertIn(f"DTSTART;VALUE=DATE:{start:%Y%m%d}", updated)
        Booking.objects.filter(pk=confirmed.pk).update(status=Booking.Status.CANCELLED)
        self.assertNotContains(self.guest.get(url), "BEGIN:VEVENT")

    def test_resource_outage_uses_local_days_and_stops_after_resolution(self):
        url = self.enable()
        room = Resource.objects.create(
            name=self.cottage.name, cottage=self.cottage, organization=self.organization, kind=Resource.Kind.COTTAGE,
        )
        end = self.today + timedelta(days=2)
        incident = Incident.objects.create(
            resource=room, description="Приватная причина", request_key=uuid4(),
            reported_at=local_time(self.today, 9), expected_end=local_time(end),
        )
        feed = self.guest.get(url)
        self.assertContains(feed, f"DTEND;VALUE=DATE:{end:%Y%m%d}")
        self.assertNotContains(feed, incident.description)
        incident.expected_end = local_time(end, 1)
        incident.save(update_fields=["expected_end"])
        self.assertContains(self.guest.get(url), f"DTEND;VALUE=DATE:{end + timedelta(days=1):%Y%m%d}")
        incident.resolved_at = timezone.now()
        incident.save(update_fields=["resolved_at"])
        self.assertNotContains(self.guest.get(url), "BEGIN:VEVENT")
