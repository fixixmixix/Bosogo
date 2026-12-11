import asyncio
import csv
import json
from datetime import datetime, time, timedelta
from email.utils import format_datetime
from gzip import compress
from io import BytesIO, StringIO
from unittest.mock import AsyncMock, Mock, patch
from urllib.error import HTTPError, URLError
from uuid import uuid4

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core import signing
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from .incidents import PHOTO_LINK_SALT, PHOTO_LINK_SECONDS
from .models import (
    Booking, BookingPayment, CleaningIncident, CleaningTask, Cottage, CottageBlock, CottageRateChange, LateTransfer,
    Membership, Organization, ProductEvent, Promise, Resource, TelegramDeliveryHeartbeat, TelegramInvite, TelegramNotice, WeatherSnapshot,
)
from .notifications import record_delivery_heartbeat
from .notifications import MAX_ATTEMPTS, acknowledge_notice, claim_notice, issue_invite, link_chat, retry_notice
from .reporting import pilot_report
from .services import finish_cleaning_in_telegram, reserve
from .telegram import begin_task, complete_task, deliver_notices, list_tasks, report_incident, send_notice


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class OwnerWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.owner = users.objects.create_user(username="owner", password="demo-test-password")
        cls.other = users.objects.create_user(username="other")
        cleaner = users.objects.create_user(username="cleaner")
        org = Organization.objects.create(name="Demo", slug="demo")
        elsewhere = Organization.objects.create(name="Other", slug="other")
        cls.owner_member = Membership.objects.create(
            organization=org, user=cls.owner, role=Membership.Role.OWNER,
        )
        Membership.objects.create(organization=elsewhere, user=cls.other, role=Membership.Role.OWNER)
        cls.cleaner = Membership.objects.create(
            organization=org, user=cleaner, role=Membership.Role.CLEANER,
        )
        cls.cottage = Cottage.objects.create(
            organization=org, cleaner=cls.cleaner, name="Домик", slug="test-cottage",
            location="Чон-Кемин", weekday_price=6500, weekend_price=8500, is_published=True,
        )

    def booking(self, *, status=Booking.Status.HOLD, expires=None, arrival=None):
        check_in = arrival or timezone.localdate()
        return Booking.objects.create(
            cottage=self.cottage, request_key=uuid4(), guest_name="Демо гость",
            guest_phone="+0000000000", check_in=check_in, check_out=check_in + timedelta(days=1),
            total_price=6500, status=status,
            hold_expires_at=expires or timezone.now() + timedelta(minutes=25),
        )

    def action(self, booking, name):
        return reverse("owner_booking_action", args=[booking.reference, name])

    def test_menu_button_toggles_sidebar_only_for_signed_in_owner(self):
        self.client.force_login(self.owner)
        page = self.client.get(reverse("owner_home"))
        self.assertContains(page, 'aria-controls="site-header" aria-expanded="true"')
        self.assertContains(page, 'data-label-show="Показать меню"')
        self.assertContains(page, '<header class="site-header nav" id="site-header">', html=False)
        self.client.logout()
        self.assertNotContains(self.client.get(reverse("owner_login")), "data-nav-toggle")

    @override_settings(BOSOGO_WEATHER_CONTACT_EMAIL="support@example.org")
    def test_cottage_weather_caches_provider_data_without_changing_booking(self):
        booking = self.booking(status=Booking.Status.CONFIRMED)
        self.client.force_login(self.owner)
        url = reverse("owner_cottage_weather", args=[self.cottage.pk])
        self.assertContains(self.client.get(reverse("owner_setup")), url)
        self.assertEqual(self.client.post(url, {"weather_latitude": "42.1234"}).status_code, 400)
        self.assertEqual(self.client.post(url, {
            "weather_latitude": "91", "weather_longitude": "77.1234",
        }).status_code, 400)
        self.assertRedirects(self.client.post(url, {
            "weather_latitude": "42.1234", "weather_longitude": "77.1234",
        }), url)

        now = timezone.now()
        last_modified = format_datetime(now - timedelta(hours=1), usegmt=True)
        expires = now + timedelta(hours=4)
        payload = {"properties": {
            "meta": {"updated_at": (now - timedelta(hours=1)).isoformat()},
            "timeseries": [{
                "time": (now + timedelta(hours=1)).isoformat(),
                "data": {
                    "instant": {"details": {"air_temperature": -3, "wind_speed": 5}},
                    "next_1_hours": {"details": {"precipitation_amount": 0}},
                },
            }],
        }}
        weather_response = BytesIO(compress(json.dumps(payload).encode()))
        weather_response.headers = {
            "Content-Encoding": "gzip", "Last-Modified": last_modified,
            "Expires": format_datetime(expires, usegmt=True),
        }
        with patch("bookings.weather.urlopen", return_value=weather_response) as fetch:
            self.assertContains(self.client.get(url), "Обновить прогноз")
            fetch.assert_not_called()
            self.assertRedirects(self.client.post(url, {"action": "refresh"}), url)
            self.assertRedirects(self.client.post(url, {"action": "refresh"}), url)
            fetch.assert_called_once()
            self.assertEqual(fetch.call_args.args[0].full_url,
                             "https://api.met.no/weatherapi/locationforecast/2.0/compact?lat=42.1234&lon=77.1234")
            self.assertIn("support@example.org", fetch.call_args.args[0].get_header("User-agent"))
        saved = WeatherSnapshot.objects.get()
        self.assertEqual(saved.next_request_at, expires.replace(microsecond=0))
        page = self.client.get(url)
        self.assertContains(page, "MET Norway")
        self.assertEqual(page.context["forecast"][0]["temperature"], -3)

        def expire_cache():
            WeatherSnapshot.objects.filter(pk=saved.pk).update(next_request_at=now - timedelta(seconds=1))

        expire_cache()
        unchanged = HTTPError("https://api.met.no", 304, "Not Modified", {}, BytesIO())
        with patch("bookings.weather.urlopen", side_effect=unchanged) as fetch:
            self.client.post(url, {"action": "refresh"})
            self.assertEqual(fetch.call_args.args[0].get_header("If-modified-since"), last_modified)
        self.assertEqual(WeatherSnapshot.objects.get().forecast, saved.forecast)
        expire_cache()
        with patch("bookings.weather.urlopen", side_effect=URLError("timeout")):
            response = self.client.post(url, {"action": "refresh"}, follow=True)
        self.assertContains(response, "Прогноз не обновился")
        self.assertEqual(response.context["forecast"][0]["precipitation"], 0)
        self.assertEqual(WeatherSnapshot.objects.get().source_updated_at, saved.source_updated_at)
        booking.refresh_from_db()
        self.assertEqual((booking.status, booking.total_price), (Booking.Status.CONFIRMED, 6500))
        self.client.force_login(self.other)
        with patch("bookings.weather.urlopen") as fetch:
            self.assertEqual(self.client.get(url).status_code, 404)
            self.assertEqual(self.client.post(url, {"action": "refresh"}).status_code, 404)
            fetch.assert_not_called()

    @override_settings(BOSOGO_SUPPORT_EMAIL="support@example.org")
    def test_owner_onboarding_preserves_existing_booking_after_closing_storefront(self):
        self.cottage.is_published = False
        self.cottage.save(update_fields=["is_published"])
        self.client.force_login(self.owner)
        setup = reverse("owner_setup")
        settings_url = reverse("owner_cottage_settings", args=[self.cottage.pk])
        self.assertContains(self.client.get(setup), "support@example.org")
        self.assertContains(self.client.get(setup), "Витрина закрыта")

        today = timezone.localdate()
        monday = today + timedelta(days=(7 - today.weekday()) % 7 or 7)
        tuesday = monday + timedelta(days=1)
        wednesday = monday + timedelta(days=2)
        self.assertEqual(self.client.post(reverse("owner_calendar_blocks"), {
            "cottage": self.cottage.pk, "check_in": monday, "check_out": tuesday,
            "reason": CottageBlock.Reason.PERSONAL,
        }).status_code, 302)

        rates = {"weekday_price": 5000, "weekend_price": 7500, "is_published": "on"}
        self.assertContains(self.client.post(settings_url, {**rates, "weekday_price": -1}),
                            "Тариф и публикация", status_code=400)
        self.cottage.refresh_from_db()
        self.assertFalse(self.cottage.is_published)
        self.assertRedirects(self.client.post(settings_url, rates), setup)
        self.assertContains(self.client.get(setup), "Витрина открыта")

        self.client.logout()
        storefront = reverse("storefront", args=[self.cottage.slug])
        request = {
            "guest_name": "Test guest", "guest_phone": "+996555000000", "request_key": uuid4(),
            "check_in": monday, "check_out": tuesday,
        }
        self.assertEqual(self.client.post(storefront, request).status_code, 409)
        response = self.client.post(storefront, {**request, "check_in": tuesday, "check_out": wednesday})
        self.assertEqual(response.status_code, 303)
        receipt_url = response["Location"]
        booking = Booking.objects.get(cottage=self.cottage)
        self.assertEqual(booking.total_price, 5000)

        self.client.force_login(self.owner)
        detail = reverse("owner_booking", args=[booking.reference])
        self.assertEqual(self.client.post(detail, {"amount": 1500}).status_code, 302)
        self.assertRedirects(self.client.post(settings_url, {
            "weekday_price": 6500, "weekend_price": 8500,
        }), setup)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.CONFIRMED)
        self.assertEqual(booking.total_price, 5000)
        self.assertEqual(booking.prepayment_amount, 1500)
        self.assertEqual(self.client.get(detail).status_code, 200)
        self.client.logout()
        self.assertEqual(self.client.get(storefront).status_code, 404)
        self.assertNotContains(self.client.get(receipt_url), "Вернуться к домику")

    def test_csv_exports_are_scoped_and_count_late_transfer_once(self):
        booking = self.booking(status=Booking.Status.COMPLETED)
        booking.guest_name = "=1+1"
        booking.prepayment_amount = 1000
        booking.prepaid_at = timezone.now()
        booking.save(update_fields=["guest_name", "prepayment_amount", "prepaid_at"])
        BookingPayment.objects.create(
            booking=booking, amount=300, method=BookingPayment.Method.CASH,
            request_key=uuid4(), recorded_by=self.owner,
        )
        original = self.booking(expires=timezone.now() - timedelta(minutes=1))
        replacement = self.booking(status=Booking.Status.CONFIRMED)
        replacement.prepayment_amount = 700
        replacement.prepaid_at = timezone.now()
        replacement.save(update_fields=["prepayment_amount", "prepaid_at"])
        LateTransfer.objects.create(
            booking=original, replacement=replacement, amount=700, reason="Поздно",
            recorded_by=self.owner, resolved_at=timezone.now(),
        )
        refunded = self.booking(expires=timezone.now() - timedelta(minutes=1))
        LateTransfer.objects.create(
            booking=refunded, amount=400, reason="Поздно", recorded_by=self.owner,
            resolved_at=timezone.now(),
        )

        organization_id = self.cottage.organization_id
        bookings_url = reverse("owner_download_export", args=[organization_id, "bookings"])
        payments_url = reverse("owner_download_export", args=[organization_id, "payments"])
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(bookings_url).status_code, 404)
        self.assertEqual(self.client.get(payments_url).status_code, 404)
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(reverse("owner_exports")), bookings_url)
        response = self.client.get(bookings_url)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertIn("attachment;", response["Content-Disposition"])
        rows = list(csv.DictReader(StringIO(b"".join(response.streaming_content).decode("utf-8-sig"))))
        row = next(row for row in rows if row["Бронь"] == str(booking.reference))
        self.assertEqual(row["Гость"], "'=1+1")
        self.assertEqual(row["Телефон"], "'+0000000000")
        self.assertEqual(row["Получено, сом"], "1300")
        response = self.client.get(payments_url)
        rows = list(csv.DictReader(StringIO(b"".join(response.streaming_content).decode("utf-8-sig"))))
        self.assertEqual(len(rows), 5)
        self.assertEqual(sum(int(row["Сумма, сом"]) for row in rows), 2000)
        self.assertEqual([row["Зачтено в бронь"] for row in rows if row["Бронь"] == str(original.reference)],
                         [str(replacement.reference)])

    def test_owner_removes_closed_booking_contact_after_confirmation(self):
        booking = self.booking(status=Booking.Status.COMPLETED)
        booking.prepayment_amount = 1500
        booking.save(update_fields=["prepayment_amount"])
        task = CleaningTask.objects.create(booking=booking, cleaner=self.cleaner)
        original_name = booking.guest_name
        manager = get_user_model().objects.create_user(username="privacy-manager")
        Membership.objects.create(
            user=manager, organization=self.cottage.organization, role=Membership.Role.MANAGER,
        )
        url = reverse("owner_anonymize_guest", args=[booking.reference])
        self.client.force_login(manager)
        self.assertEqual(self.client.post(url, {"confirmed": "yes"}).status_code, 404)
        self.assertEqual(self.client.get(reverse("owner_exports")).status_code, 404)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(url, {"confirmed": "yes"}).status_code, 409)
        task.done_at = timezone.now()
        task.save(update_fields=["done_at"])
        self.assertEqual(self.client.post(url).status_code, 400)
        booking.refresh_from_db()
        self.assertEqual(booking.guest_name, original_name)

        detail = reverse("owner_booking", args=[booking.reference])
        self.assertRedirects(self.client.post(url, {"confirmed": "yes"}), detail)
        booking.refresh_from_db()
        timestamp = booking.guest_anonymized_at
        self.assertIsNotNone(timestamp)
        self.assertEqual(booking.guest_anonymized_by, self.owner)
        self.assertEqual(booking.guest_phone, "")
        self.assertEqual(booking.prepayment_amount, 1500)
        self.assertNotContains(self.client.get(detail), original_name)
        self.assertRedirects(self.client.post(url, {"confirmed": "yes"}), detail)
        booking.refresh_from_db()
        self.assertEqual(booking.guest_anonymized_at, timestamp)

    @override_settings(TELEGRAM_BOT_USERNAME="pilot_test_bot")
    def test_new_owner_can_create_publish_and_share_first_cottage(self):
        organization = Organization.objects.create(name="First cottage", slug="first-cottage")
        user = get_user_model().objects.create_user(username="first-owner")
        Membership.objects.create(organization=organization, user=user, role=Membership.Role.OWNER)
        self.client.force_login(user)
        setup = reverse("owner_setup")
        add = reverse("owner_add_cottage")
        add_booking_url = reverse("owner_add_booking")
        home = self.client.get(reverse("owner_home"))
        self.assertContains(home, add)
        self.assertNotContains(home, add_booking_url)
        self.assertRedirects(self.client.get(add_booking_url), add)
        self.assertContains(self.client.get(setup), add)
        initial = self.client.get(add).context["form"].initial
        self.assertEqual(initial["organization"], organization.pk)
        data = {
            "organization": organization.pk, "request_key": initial["request_key"],
            "name": "Домик у озера", "location": "Иссык-Куль",
            "description": "Домик на четыре места.", "weekday_price": 4000, "weekend_price": 6000,
        }
        self.assertEqual(self.client.post(add, {**data, "organization": self.cottage.organization_id}).status_code,
                         400)
        self.assertEqual(self.client.post(add, {**data, "weekend_price": -1}).status_code, 400)
        self.assertFalse(Cottage.objects.filter(organization=organization).exists())
        self.assertRedirects(self.client.post(add, data), setup)
        self.assertRedirects(self.client.post(add, data), setup)
        self.assertEqual(self.client.post(add, {**data, "name": "Другая карточка"}).status_code, 409)
        cottage = Cottage.objects.get(organization=organization)
        self.assertFalse(cottage.is_published)
        storefront = reverse("storefront", args=[cottage.slug])
        self.assertEqual(self.client.get(storefront).status_code, 404)
        setup_page = self.client.get(setup)
        self.assertNotContains(setup_page, storefront)
        self.assertContains(self.client.get(reverse("owner_home")), add_booking_url)
        blocks_url = reverse("owner_calendar_blocks")
        for target in (add_booking_url, blocks_url):
            self.assertContains(setup_page, f"{target}?cottage={cottage.pk}")
            self.assertEqual(self.client.get(target, {"cottage": cottage.pk}).context["form"]["cottage"].value(), cottage.pk)
            self.assertIsNone(self.client.get(target, {"cottage": self.cottage.pk}).context["form"]["cottage"].value())

        today = timezone.localdate()
        self.assertRedirects(self.client.post(blocks_url, {
            "cottage": cottage.pk, "check_in": today + timedelta(days=1), "check_out": today + timedelta(days=2),
            "reason": CottageBlock.Reason.PERSONAL,
        }), blocks_url)
        manual_form = self.client.get(add_booking_url, {"cottage": cottage.pk}).context["form"]
        self.assertEqual(self.client.post(add_booking_url, {
            "cottage": cottage.pk, "check_in": today + timedelta(days=5), "check_out": today + timedelta(days=6),
            "source": Booking.Source.WHATSAPP, "request_key": manual_form.initial["request_key"],
            "guest_name": "Ручная бронь", "guest_phone": "+0000000001",
        }).status_code, 302)
        settings = reverse("owner_cottage_settings", args=[cottage.pk])
        self.assertRedirects(self.client.post(settings, {
            "weekday_price": 4000, "weekend_price": 6000, "is_published": "on",
        }), setup)
        page = self.client.get(setup)
        self.assertContains(page, f"http://testserver{storefront}")
        self.assertContains(page, f"http://testserver{storefront}?utm_source=whatsapp")
        self.assertContains(page, "Первая заявка ещё не подтверждена.")
        self.assertNotContains(page, "Первое подтверждение с витрины")

        guest = Client()
        page = guest.get(storefront, {"utm_source": "whatsapp"})
        self.assertContains(page, "Домик у озера")
        self.assertContains(page, "6000")
        fields = {
            "guest_name": "Гость с витрины", "guest_phone": "+996555000002",
            "request_key": page.context["form"].initial["request_key"], "source": Booking.Source.WHATSAPP,
            "check_in": today + timedelta(days=1), "check_out": today + timedelta(days=2),
        }
        self.assertEqual(guest.post(storefront, fields).status_code, 409)
        self.assertEqual(guest.post(storefront, {
            **fields, "check_in": today + timedelta(days=2), "check_out": today + timedelta(days=3),
        }).status_code, 303)
        public_booking = Booking.objects.get(cottage=cottage, status=Booking.Status.HOLD)
        detail = reverse("owner_booking", args=[public_booking.reference])
        self.assertNotContains(self.client.get(setup), "Первое подтверждение с витрины")
        self.assertRedirects(self.client.post(detail, {"amount": 1000}), detail)
        completed_setup = self.client.get(setup)
        self.assertContains(completed_setup, "Первое подтверждение с витрины")
        self.assertContains(completed_setup, detail)
        self.assertNotContains(completed_setup, "Первая заявка ещё не подтверждена.")

        assignment = reverse("owner_cottage_cleaner_settings", args=[cottage.pk])
        self.assertContains(completed_setup, assignment)
        self.assertEqual(self.client.post(assignment, {"cleaner": self.cleaner.pk}).status_code, 400)
        pilot_cleaner = Membership.objects.create(
            organization=organization, user=self.cleaner.user, role=Membership.Role.CLEANER,
        )
        self.assertRedirects(self.client.post(assignment, {"cleaner": pilot_cleaner.pk}), assignment)
        invite = self.client.post(reverse("owner_telegram"), {"membership": pilot_cleaner.pk})
        self.assertContains(invite, "https://t.me/pilot_test_bot?start=")
        token = invite.context["token_link"].split("?start=", 1)[1]
        self.assertEqual(link_chat(token, 500), organization.name)

        departure = timezone.make_aware(datetime.combine(public_booking.check_out, time(13)))
        with patch("django.utils.timezone.now", return_value=departure):
            self.assertRedirects(self.client.post(self.action(public_booking, "checkout")), detail)
            notice = claim_notice()
        task = CleaningTask.objects.get(booking=public_booking)
        self.assertEqual(task.cleaner, pilot_cleaner)
        self.assertEqual(notice.kind, TelegramNotice.Kind.CLEANING_CREATED)
        bot = Mock(send_message=AsyncMock())
        with patch("django.utils.timezone.now", return_value=departure):
            async_to_sync(send_notice)(bot, notice)
            acknowledge_notice(notice)
        args, kwargs = bot.send_message.await_args
        self.assertEqual(args[0], 500)
        callback = Mock(
            data=kwargs["reply_markup"].inline_keyboard[0][0].callback_data,
            answer=AsyncMock(), message=Mock(chat=Mock(id=500), edit_reply_markup=AsyncMock()),
        )
        self.assertRedirects(self.client.post(assignment, {"cleaner": ""}), assignment)
        cottage.refresh_from_db()
        self.assertIsNone(cottage.cleaner_id)
        with patch("django.utils.timezone.now", return_value=departure):
            async_to_sync(complete_task)(callback)
        task.refresh_from_db()
        self.assertEqual(task.cleaner, pilot_cleaner)
        self.assertIsNotNone(task.done_at)
        self.assertContains(self.client.get(detail), "Уборка завершена")

    def test_owner_can_edit_or_clear_instructions_without_changing_rates(self):
        url = reverse("owner_cottage_settings", args=[self.cottage.pk])
        setup = reverse("owner_setup")
        rates = {"weekday_price": 6500, "weekend_price": 8500, "is_published": "on"}
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(url, {**rates, "prepayment_instructions": "Чужой текст"}).status_code, 404)
        self.client.force_login(self.owner)
        text = "  Переведите 1000 сом после согласования.  "
        self.assertRedirects(self.client.post(url, {**rates, "prepayment_instructions": text}), setup)
        self.assertRedirects(self.client.post(url, rates), setup)
        self.cottage.refresh_from_db()
        self.assertEqual(self.cottage.prepayment_instructions, text.strip())
        self.assertFalse(self.cottage.rate_changes.exists())
        self.assertEqual(self.client.post(url, {**rates, "prepayment_instructions": "x" * 501}).status_code, 400)
        self.assertRedirects(self.client.post(url, {**rates, "prepayment_instructions": ""}), setup)
        self.cottage.refresh_from_db()
        self.assertEqual(self.cottage.prepayment_instructions, "")

    def test_only_owner_can_configure_or_clear_the_requested_prepayment(self):
        url = reverse("owner_cottage_settings", args=[self.cottage.pk])
        setup = reverse("owner_setup")
        rates = {"weekday_price": self.cottage.weekday_price, "weekend_price": self.cottage.weekend_price}
        setting = {"requested_prepayment_amount": 1500}
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(url, {**rates, **setting}).status_code, 404)
        self.client.force_login(self.owner)
        self.assertRedirects(self.client.post(url, {**rates, **setting}), setup)
        self.assertRedirects(self.client.post(url, rates), setup)
        self.assertEqual(Cottage.objects.get(pk=self.cottage.pk).requested_prepayment_amount, 1500)
        self.assertEqual(self.client.post(url, {**rates, "requested_prepayment_amount": 0}).status_code, 400)
        self.assertRedirects(self.client.post(url, {**rates, "requested_prepayment_amount": ""}), setup)
        self.assertIsNone(Cottage.objects.get(pk=self.cottage.pk).requested_prepayment_amount)

    def test_telegram_worker_heartbeat_is_checked_even_with_an_empty_queue(self):
        output = StringIO()
        with self.assertRaises(CommandError):
            call_command("telegram_queue_status", "--max-worker-age", "120", stdout=output)
        self.assertTrue(json.loads(output.getvalue())["worker_stale"])

        with (
            patch("bookings.telegram.claim_notice", return_value=None) as poll,
            patch("bookings.telegram.record_delivery_heartbeat", wraps=record_delivery_heartbeat) as heartbeat,
            patch("bookings.telegram.asyncio.sleep", new_callable=AsyncMock, side_effect=[None, asyncio.CancelledError]),
            self.assertRaises(asyncio.CancelledError),
        ):
            async_to_sync(deliver_notices)(Mock())
        self.assertEqual(poll.call_count, 2)
        heartbeat.assert_called_once()
        self.assertEqual(TelegramDeliveryHeartbeat.objects.count(), 1)
        output = StringIO()
        call_command("telegram_queue_status", "--max-worker-age", "120", stdout=output)
        current = json.loads(output.getvalue())
        self.assertEqual(current["ready"], 0)
        self.assertFalse(current["worker_stale"])
        self.assertIsNotNone(current["worker_last_poll_at"])

        TelegramDeliveryHeartbeat.objects.update(last_polled_at=timezone.now() - timedelta(minutes=3))
        output = StringIO()
        with self.assertRaises(CommandError):
            call_command("telegram_queue_status", "--max-worker-age", "120", stdout=output)
        self.assertTrue(json.loads(output.getvalue())["worker_stale"])

    def test_telegram_queue_status_counts_only_actionable_notices_and_respects_scope(self):
        now = timezone.now()
        Membership.objects.filter(pk=self.owner_member.pk).update(telegram_chat_id=100)
        other = Membership.objects.get(user=self.other)
        other.telegram_chat_id = 200
        other.save(update_fields=["telegram_chat_id"])
        other_cottage = Cottage.objects.create(
            organization=other.organization, name="Other", slug="other-queue", location="Other",
            weekday_price=1000, weekend_price=1000,
        )

        def notice(recipient, offset, *, expired=False, failed=False, cottage=None):
            booking = self.booking(expires=now + timedelta(minutes=-1 if expired else 5))
            if cottage:
                booking.cottage = cottage
                booking.save(update_fields=["cottage"])
            return TelegramNotice.objects.create(
                booking=booking, recipient=recipient, kind=TelegramNotice.Kind.HOLD_CREATED,
                next_attempt_at=now + timedelta(seconds=offset), failed_at=now if failed else None,
            )

        notice(self.owner_member, -150)
        notice(self.owner_member, 60)
        notice(self.owner_member, -400, expired=True)
        exhausted = notice(self.owner_member, -500, failed=True)
        notice(self.owner_member, -500, expired=True, failed=True)
        notice(other, -240, cottage=other_cottage)
        self.client.force_login(self.owner)
        summary = self.client.get(reverse("owner_telegram_delivery")).context["queue"]
        self.assertEqual((summary["ready"], summary["deferred"], summary["failed"]), (1, 1, 1))
        self.assertLess(summary["oldest_ready_seconds"], 200)
        output = StringIO()
        with self.assertRaises(CommandError):
            call_command("telegram_queue_status", stdout=output)
        self.assertTrue(json.loads(output.getvalue())["overdue"])
        output = StringIO()
        call_command("telegram_queue_status", "--max-ready-age", "300", stdout=output)
        report = json.loads(output.getvalue())
        self.assertFalse(report["overdue"])
        self.assertEqual(report["ready"], 2)
        self.assertEqual(report["failed"], 1)

        output = StringIO()
        with self.assertRaisesMessage(CommandError, "has exhausted its delivery attempts"):
            call_command("telegram_queue_status", "--max-ready-age", "300", "--fail-on-exhausted", stdout=output)
        self.assertEqual(json.loads(output.getvalue())["failed"], 1)

        exhausted.delete()
        output = StringIO()
        call_command("telegram_queue_status", "--max-ready-age", "300", "--fail-on-exhausted", stdout=output)
        self.assertEqual(json.loads(output.getvalue())["failed"], 0)

    def test_only_owners_can_change_rates_or_publish_their_organization(self):
        settings_url = reverse("owner_cottage_settings", args=[self.cottage.pk])
        rates = {"weekday_price": 1, "weekend_price": 1, "is_published": "on"}
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get(reverse("owner_setup")), self.cottage.name)
        self.assertEqual(self.client.post(settings_url, rates).status_code, 404)
        history_url = reverse("owner_cottage_rate_history", args=[self.cottage.pk])
        self.assertEqual(self.client.get(history_url).status_code, 404)

        manager = get_user_model().objects.create_user(username="setup-manager")
        Membership.objects.create(
            organization=self.cottage.organization, user=manager, role=Membership.Role.MANAGER,
        )
        self.client.force_login(manager)
        self.assertEqual(self.client.get(reverse("owner_setup")).status_code, 404)
        self.assertEqual(self.client.get(reverse("owner_add_cottage")).status_code, 404)
        self.assertEqual(self.client.post(reverse("owner_add_cottage"), rates).status_code, 404)
        self.assertEqual(self.client.get(reverse("owner_bulk_pricing")).status_code, 404)
        self.assertEqual(self.client.post(settings_url, rates).status_code, 404)
        self.assertEqual(self.client.get(history_url).status_code, 404)
        self.cottage.refresh_from_db()
        self.assertEqual(self.cottage.weekday_price, 6500)

    def test_rate_history_records_individual_price_changes_and_paginates(self):
        self.client.force_login(self.owner)
        setup = reverse("owner_setup")
        settings_url = reverse("owner_cottage_settings", args=[self.cottage.pk])
        history_url = reverse("owner_cottage_rate_history", args=[self.cottage.pk])
        self.assertContains(self.client.get(settings_url), history_url)
        self.assertContains(self.client.get(history_url), "Изменений тарифов пока нет.")
        self.assertRedirects(self.client.post(settings_url, {"weekday_price": 6500, "weekend_price": 8500}), setup)
        self.assertEqual(self.cottage.rate_changes.count(), 0)

        rates = {"weekday_price": 7100, "weekend_price": 8500}
        self.assertRedirects(self.client.post(settings_url, rates), setup)
        self.assertRedirects(self.client.post(settings_url, rates), setup)
        first_change = self.cottage.rate_changes.get()
        self.assertEqual(first_change.actor, self.owner)
        self.assertEqual((first_change.previous_weekday_price, first_change.weekday_price), (6500, 7100))
        self.assertContains(self.client.get(history_url), "6\xa0500 → 7\xa0100")

        self.cottage.refresh_from_db()
        CottageRateChange.objects.bulk_create([
            CottageRateChange.from_cottage(self.cottage, None, (6600, 8500)) for _ in range(20)
        ])
        first = self.client.get(history_url)
        second = self.client.get(history_url, {"page": 2})
        self.assertEqual(len(first.context["page"]), 20)
        self.assertContains(first, "?page=2")
        self.assertNotContains(first, "6\xa0500 → 7\xa0100")
        self.assertContains(second, "6\xa0500 → 7\xa0100")
        self.assertContains(second, self.owner.get_username())

    def test_bulk_pricing_requires_preview_and_preserves_bookings_and_unselected_rates(self):
        second = Cottage.objects.create(
            organization=self.cottage.organization, name="Второй домик", slug="bulk-second",
            weekday_price=5000, weekend_price=7200,
        )
        booking = self.booking(status=Booking.Status.CONFIRMED)
        self.client.force_login(self.owner)
        url = reverse("owner_bulk_pricing")
        setup = reverse("owner_setup")
        self.assertContains(self.client.get(setup), url)
        self.assertEqual(list(self.client.get(url).context["form"].fields), ["cottages", "weekday_price", "weekend_price"])
        data = {"action": "preview", "cottages": [self.cottage.pk, second.pk], "weekday_price": 4100}
        self.assertEqual(self.client.post(url, {**data, "weekday_price": 2**31}).status_code, 400)
        preview = self.client.post(url, data)
        self.assertContains(preview, "5\xa0000 → 4\xa0100")
        self.assertContains(preview, "7\xa0200 → 7\xa0200")
        self.assertFalse(CottageRateChange.objects.exists())
        second.refresh_from_db()
        self.assertEqual(second.weekday_price, 5000)

        apply = {"action": "apply", "preview": preview.context["preview"]}
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(url, apply).status_code, 409)
        self.client.force_login(self.owner)
        self.assertRedirects(self.client.post(url, apply), setup)
        self.assertRedirects(self.client.post(url, apply), setup)
        booking.refresh_from_db()
        self.cottage.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(booking.total_price, 6500)
        self.assertEqual((self.cottage.weekday_price, self.cottage.weekend_price), (4100, 8500))
        self.assertTrue(self.cottage.is_published)
        self.assertEqual((second.weekday_price, second.weekend_price), (4100, 7200))
        self.assertEqual(list(CottageRateChange.objects.order_by("cottage_id").values_list(
            "actor_id", "previous_weekday_price", "weekday_price",
        )), [(self.owner.pk, 6500, 4100), (self.owner.pk, 5000, 4100)])
        history_url = reverse("owner_cottage_rate_history", args=[second.pk])
        self.assertContains(self.client.get(history_url), "5\xa0000 → 4\xa0100")
        tomorrow = timezone.localdate() + timedelta(days=1)
        sunday = tomorrow + timedelta(days=(6 - tomorrow.weekday()) % 7)
        new_booking = reserve(
            self.cottage.pk, check_in=sunday, check_out=sunday + timedelta(days=1),
            guest_name="Демо гость", guest_phone="+0000000000", request_key=uuid4(),
        )
        self.assertEqual(new_booking.total_price, 4100)

    def test_bulk_pricing_rolls_back_when_one_rate_changes_or_owner_loses_access(self):
        other_org = Membership.objects.get(user=self.other).organization
        second = Cottage.objects.create(
            organization=other_org, name="Другой домик", slug="bulk-other",
            weekday_price=5000, weekend_price=7200,
        )
        self.client.force_login(self.owner)
        url = reverse("owner_bulk_pricing")
        data = {"action": "preview", "cottages": [self.cottage.pk, second.pk], "weekend_price": 9000}
        self.assertEqual(self.client.post(url, data).status_code, 400)
        granted = Membership.objects.create(organization=other_org, user=self.owner, role=Membership.Role.OWNER)
        preview = self.client.post(url, data).context["preview"]
        Cottage.objects.filter(pk=second.pk).update(weekend_price=8000)
        stale = self.client.post(url, {"action": "apply", "preview": preview})
        self.assertContains(stale, "Тарифы изменились после предпросмотра", status_code=409)
        self.assertFalse(stale.context["preview"])
        preserved = stale.context["form"]
        self.assertEqual(set(preserved["cottages"].value()), {str(self.cottage.pk), str(second.pk)})
        self.assertEqual(preserved["weekend_price"].value(), 9000)
        self.assertIsNone(preserved["weekday_price"].value())
        fresh = self.client.post(url, data)
        self.assertContains(fresh, "8\xa0000 → 9\xa0000")
        preview = fresh.context["preview"]
        granted.delete()
        self.assertEqual(self.client.post(url, {"action": "apply", "preview": preview}).status_code, 404)
        self.cottage.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((self.cottage.weekend_price, second.weekend_price), (8500, 8000))
        self.assertFalse(CottageRateChange.objects.exists())

    def test_login_and_scope_exclude_other_organizations(self):
        booking = self.booking()
        detail = reverse("owner_booking", args=[booking.reference])
        self.assertEqual(self.client.get(detail).status_code, 302)
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get(reverse("owner_home")), booking.guest_name)
        self.assertEqual(self.client.get(detail).status_code, 404)
        self.assertEqual(self.client.post(detail, {"amount": 2000}).status_code, 404)
        self.assertEqual(self.client.post(self.action(booking, "cancel")).status_code, 404)
        self.client.force_login(self.cleaner.user)
        self.assertEqual(self.client.get(reverse("owner_home")).status_code, 404)

    def test_prepayment_updates_status_and_balance_once(self):
        booking = self.booking()
        self.client.force_login(self.owner)
        detail = reverse("owner_booking", args=[booking.reference])
        self.assertEqual(self.client.post(detail, {"amount": 7000}).status_code, 409)
        self.assertEqual(self.client.post(detail, {"amount": 2000}).status_code, 302)
        booking.refresh_from_db()
        paid_at = booking.prepaid_at
        self.assertEqual(booking.status, Booking.Status.CONFIRMED)
        self.assertEqual(booking.amount_due, 4500)
        self.assertEqual(self.client.post(detail, {"amount": 2000}).status_code, 302)
        booking.refresh_from_db()
        self.assertEqual(booking.prepaid_at, paid_at)
        self.assertEqual(self.client.post(detail, {"amount": 3000}).status_code, 409)

    def test_refund_updates_statement_and_does_not_reduce_gross_receipts(self):
        booking = self.booking(status=Booking.Status.CANCELLED)
        booking.prepayment_amount = 2000
        booking.prepaid_at = timezone.now()
        booking.save(update_fields=["prepayment_amount", "prepaid_at"])
        url = reverse("owner_refund_payment", args=[booking.reference])
        detail = reverse("owner_booking", args=[booking.reference])
        data = {"amount": 700, "method": "transfer", "request_key": uuid4(), "note": "Отмена заезда"}
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(url, data).status_code, 404)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(url, {**data, "note": ""}).status_code, 400)
        self.assertRedirects(self.client.post(url, data), detail)
        self.assertRedirects(self.client.post(url, data), detail)
        self.assertEqual(self.client.post(url, {**data, "request_key": uuid4(), "amount": 1301}).status_code, 409)
        self.assertEqual(booking.payments.count(), 1)
        self.assertEqual(booking.amount_paid, 1300)
        self.assertContains(self.client.get(detail), "Отмена заезда")
        report = self.client.get(reverse("owner_statistics")).context
        self.assertEqual(report["receipts"], {"count": 1, "total": 2000})
        self.assertEqual(dict(report["cash_totals"])["Записанные возвраты"], 700)
        self.assertEqual(dict(report["cash_totals"])["Поступления за вычетом записанных возвратов"], 1300)
        export = self.client.get(reverse("owner_download_export", args=[self.cottage.organization_id, "payments"]))
        rows = list(csv.DictReader(StringIO(b"".join(export.streaming_content).decode("utf-8-sig"))))
        self.assertEqual({row["Операция"]: row["Сумма, сом"] for row in rows},
                         {"Предоплата": "2000", "Возврат за проживание": "-700"})

    def test_partial_payments_track_balance_and_reject_replays_or_overpayment(self):
        booking = self.booking(status=Booking.Status.CONFIRMED)
        booking.prepayment_amount = 2000
        booking.save(update_fields=["prepayment_amount"])
        url = reverse("owner_add_payment", args=[booking.reference])
        first = {"amount": 1000, "method": "cash", "request_key": uuid4()}
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(url, first).status_code, 404)
        self.client.force_login(self.owner)
        for _ in range(2):
            self.assertEqual(self.client.post(url, first).status_code, 302)
        self.assertEqual(self.client.post(url, {**first, "amount": 1100}).status_code, 409)
        self.assertEqual(booking.payments.count(), 1)
        self.assertEqual(booking.amount_due, 3500)
        second = {"amount": 3500, "method": "transfer", "request_key": uuid4()}
        self.assertEqual(self.client.post(url, {**second, "amount": 3501}).status_code, 409)
        self.assertEqual(self.client.post(url, second).status_code, 302)
        self.assertEqual(booking.payments.count(), 2)
        self.assertEqual(booking.amount_due, 0)
        self.assertContains(self.client.get(url), "Бронь оплачена полностью")

    def manual_data(self):
        tomorrow = timezone.localdate() + timedelta(days=1)
        return {
            "cottage": self.cottage.pk,
            "source": Booking.Source.PHONE,
            "check_in": tomorrow,
            "check_out": tomorrow + timedelta(days=1),
            "guest_name": "Ручная бронь",
            "guest_phone": "+0000000000",
            "request_key": uuid4(),
            "prepayment_amount": 1000,
        }

    def test_manual_booking_blocks_storefront_and_is_safe_to_retry(self):
        self.client.force_login(self.owner)
        url = reverse("owner_add_booking")
        data = self.manual_data()
        created = self.client.post(url, data)
        self.assertEqual(created.status_code, 302)
        self.assertEqual(self.client.post(url, data)["Location"], created["Location"])
        booking = Booking.objects.get()
        self.assertEqual(booking.status, Booking.Status.CONFIRMED)
        self.assertEqual(booking.source, Booking.Source.PHONE)
        self.assertEqual(booking.prepayment_amount, 1000)
        storefront = reverse("storefront", args=[self.cottage.slug])
        public_fields = {
            key: data[key] for key in ("check_in", "check_out", "guest_name", "guest_phone")
        }
        self.assertEqual(self.client.post(storefront, {**public_fields, "request_key": uuid4()}).status_code, 409)

    def test_manual_booking_respects_active_hold_and_other_organizations(self):
        url = reverse("owner_add_booking")
        data = self.manual_data()
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(url, data).status_code, 400)
        self.assertFalse(Booking.objects.exists())
        self.client.force_login(self.owner)
        reserve(
            self.cottage.pk, check_in=data["check_in"], check_out=data["check_out"],
            guest_name="Гость с сайта", guest_phone="+0000000000", request_key=uuid4(),
        )
        self.assertEqual(self.client.post(url, data).status_code, 409)
        self.assertEqual(Booking.objects.get().source, Booking.Source.STOREFRONT)

    def test_pilot_report_tracks_attribution_receipts_cancellations_and_cleaning_delay(self):
        now = timezone.now()
        today = timezone.localdate(now)
        storefront = reverse("storefront", args=[self.cottage.slug])
        tagged = self.client.get(storefront, {"utm_source": "InStaGram"})
        self.assertContains(tagged, 'name="source" value="instagram"')
        self.assertEqual(self.client.get(storefront, {"utm_source": "unlisted"}).context["form"]["source"].value(),
                         Booking.Source.STOREFRONT)

        public = {
            "guest_name": "Pilot test", "guest_phone": "+0000000000", "check_in": today,
            "check_out": today + timedelta(days=1), "request_key": uuid4(), "source": "instagram",
        }
        self.assertEqual(self.client.post(storefront, public).status_code, 303)
        self.assertEqual(self.client.post(storefront, public).status_code, 303)
        booking = Booking.objects.get(cottage=self.cottage)
        self.assertEqual(booking.source, Booking.Source.INSTAGRAM)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(reverse("owner_booking", args=[booking.reference]), {
            "amount": 1200,
        }).status_code, 302)
        self.assertEqual(self.client.post(reverse("owner_add_payment", args=[booking.reference]), {
            "amount": 500, "method": "cash", "request_key": uuid4(),
        }).status_code, 302)
        for _ in range(2):
            self.assertEqual(self.client.post(self.action(booking, "cancel")).status_code, 302)

        self.assertEqual(self.client.post(reverse("owner_add_booking"), {
            **self.manual_data(), "source": Booking.Source.PARTNER,
        }).status_code, 302)
        manual = Booking.objects.get(source=Booking.Source.PARTNER)
        historical = self.booking(status=Booking.Status.COMPLETED)
        CleaningTask.objects.create(booking=historical)
        CleaningTask.objects.create(booking=manual, done_at=now - timedelta(hours=1))
        CleaningTask.objects.filter(booking__in=[historical, manual]).update(
            created_at=now - timedelta(hours=26),
        )
        older = self.booking(status=Booking.Status.COMPLETED)
        Booking.objects.filter(pk=older.pk).update(
            prepaid_at=now - timedelta(days=31), prepayment_amount=999,
        )
        older_task = CleaningTask.objects.create(booking=older)
        CleaningTask.objects.filter(pk=older_task.pk).update(created_at=now - timedelta(days=31))

        report = self.client.get(reverse("owner_statistics"))
        self.assertEqual(report.context["sources"], [("Instagram", 1, 1, 1, 1, 100.0), ("Партнёр", 0, 1, 0, 0, None)])
        self.assertEqual(report.context["receipts"], {"count": 3, "total": 2700})
        self.assertEqual(report.context["cleaning_delay"], {"overdue": 1, "completed_late": 1})
        self.assertEqual(ProductEvent.objects.filter(
            booking=booking, name=ProductEvent.Name.BOOKING_CANCELLED,
        ).count(), 1)

    def test_statistics_records_each_transition_once_and_excludes_demo(self):
        self.cottage.is_demo = True
        self.cottage.save(update_fields=["is_demo"])
        today = timezone.localdate()
        data = {
            "check_in": today, "check_out": today + timedelta(days=1),
            "guest_name": "Демо", "guest_phone": "+0000000000", "request_key": uuid4(),
        }
        booking = reserve(self.cottage.pk, **data)
        self.assertEqual(reserve(self.cottage.pk, **data), booking)
        self.client.force_login(self.owner)
        detail = reverse("owner_booking", args=[booking.reference])
        for _ in range(2):
            self.assertEqual(self.client.post(detail, {"amount": 1000}).status_code, 302)
        for action in ("checkout", "checkout", "cleaned", "cleaned"):
            self.assertEqual(self.client.post(self.action(booking, action)).status_code, 302)

        url = reverse("owner_statistics")
        self.assertEqual([count for _, count in self.client.get(url).context["metrics"]], [0] * 5)
        report = self.client.get(url, {"demo": "1"})
        self.assertEqual([count for _, count in report.context["metrics"]], [1, 1, 1, 1, 0])
        self.assertEqual(report.context["sources"], [("Витрина", 1, 1, 0, 1, 100.0)])
        self.assertEqual(ProductEvent.objects.filter(booking=booking).count(), 4)

        self.client.force_login(self.other)
        report = self.client.get(url, {"demo": "1"})
        self.assertEqual([count for _, count in report.context["metrics"]], [0] * 5)
        self.assertEqual(report.context["sources"], [])

    def test_funnel_matches_each_hold_to_a_confirmation_by_period_end(self):
        day = timezone.localdate() - timedelta(days=1)
        noon = timezone.make_aware(datetime.combine(day, time(12)))
        one_day = timedelta(days=1)
        one_minute = timedelta(minutes=1)
        for held_at, confirmed_at in (
            (noon, noon + one_minute),
            (noon, noon + one_day),
            (noon, noon - one_minute),
            (noon, None),
            (noon - one_day, noon),
            (None, noon),
        ):
            booking = self.booking()
            Booking.objects.filter(pk=booking.pk).update(source=Booking.Source.INSTAGRAM)
            for name, occurred_at in (
                (ProductEvent.Name.HOLD_CREATED, held_at),
                (ProductEvent.Name.BOOKING_CONFIRMED, confirmed_at),
            ):
                if occurred_at is not None:
                    event = ProductEvent.objects.create(booking=booking, name=name)
                    ProductEvent.objects.filter(pk=event.pk).update(occurred_at=occurred_at)

        self.client.force_login(self.owner)
        url = reverse("owner_statistics")
        period = {"date_from": day.isoformat(), "date_to": day.isoformat()}
        page = self.client.get(url, period)
        self.assertEqual(page.context["sources"], [("Instagram", 4, 4, 0, 1, 25.0)])
        self.assertContains(page, "Конверсия резервов")
        response = self.client.get(url, {**period, "format": "csv"})
        rows = csv.DictReader(StringIO(b"".join(response.streaming_content).decode("utf-8-sig")))
        source = {row["Показатель"]: row["Значение"] for row in rows if row["Раздел"] == "Instagram"}
        self.assertEqual(source["Подтверждённые резервы периода"], "1")
        self.assertEqual(source["Конверсия резервов, %"], "25.0")

    def test_calendar_uses_the_same_dates_and_scope_as_reservation(self):
        today = timezone.localdate()
        confirmed = self.booking(status=Booking.Status.CONFIRMED)
        self.booking(arrival=today + timedelta(days=1), expires=timezone.now() - timedelta(seconds=1))
        held = self.booking(arrival=today + timedelta(days=2))
        self.booking(status=Booking.Status.CANCELLED, arrival=today + timedelta(days=3))
        outside = Cottage.objects.create(
            organization=Membership.objects.get(user=self.other).organization,
            name="Чужой домик", slug="elsewhere", location="Бишкек",
            weekday_price=1000, weekend_price=2000,
        )
        url = reverse("owner_calendar")
        self.client.force_login(self.owner)
        response = self.client.get(url)
        (cottage, cells), = response.context["rows"]
        self.assertEqual(cottage, self.cottage)
        self.assertEqual(cells[:4], [confirmed, None, held, None])
        self.assertNotContains(response, outside.name)
        self.assertContains(response, reverse("owner_booking", args=[held.reference]))
        self.assertEqual(self.client.get(url, {"start": "9999-12-31"}).status_code, 200)
        self.client.force_login(self.cleaner.user)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_calendar_paginates_cottages_without_losing_the_selected_period(self):
        start = timezone.localdate() + timedelta(days=9)
        Cottage.objects.bulk_create([
            Cottage(
                organization=self.cottage.organization, name="A Cottage", slug=f"calendar-cottage-{number}",
                weekday_price=1000, weekend_price=1000,
            )
            for number in range(20)
        ])
        booking = self.booking(status=Booking.Status.CONFIRMED, arrival=start)
        self.client.force_login(self.owner)
        url = reverse("owner_calendar")

        first = self.client.get(url, {"start": start.isoformat()})
        self.assertEqual(len(first.context["rows"]), 20)
        self.assertNotContains(first, reverse("owner_booking", args=[booking.reference]))
        self.assertContains(first, f"?start={start.isoformat()}&amp;page=2")

        second = self.client.get(url, {"start": start.isoformat(), "page": 2})
        (cottage, cells), = second.context["rows"]
        self.assertEqual(cottage, self.cottage)
        self.assertEqual(cells[:2], [booking, None])
        self.assertEqual(second.context["days"][0], start)
        self.assertContains(second, f"?start={(start + timedelta(days=14)).isoformat()}&amp;page=2")
        self.assertContains(second, f"?start={start.isoformat()}&amp;page=1")
        self.assertEqual(self.client.get(url, {"page": "invalid"}).context["cottage_page"].number, 1)

    def test_late_transfer_keeps_other_booking_and_creates_only_one_replacement(self):
        expired = self.booking(expires=timezone.now() - timedelta(minutes=1))
        Booking.objects.filter(pk=expired.pk).update(created_at=timezone.now() - timedelta(minutes=31))
        competing = self.booking(status=Booking.Status.CONFIRMED)
        self.client.force_login(self.other)
        url = reverse("owner_late_transfer", args=[expired.reference])
        payment = {"action": "record", "amount": 2000, "reason": "Перевод после истечения резерва"}
        self.assertEqual(self.client.post(url, payment).status_code, 404)

        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(url, payment).status_code, 302)
        self.assertEqual(self.client.post(url, payment).status_code, 302)
        self.assertContains(self.client.get(url), payment["reason"])
        dates = {"action": "replace", "check_in": expired.check_in, "check_out": expired.check_out}
        self.assertEqual(self.client.post(url, dates).status_code, 409)
        competing.refresh_from_db()
        self.assertEqual(competing.status, Booking.Status.CONFIRMED)
        self.assertIsNone(expired.late_transfer.resolved_at)

        dates.update(check_in=expired.check_out, check_out=expired.check_out + timedelta(days=1))
        self.assertEqual(self.client.post(url, dates).status_code, 302)
        self.assertEqual(self.client.post(url, dates).status_code, 302)
        expired.refresh_from_db()
        replacement = expired.late_transfer.replacement
        self.assertTrue(expired.hold_expired)
        self.assertEqual(expired.amount_paid, 0)
        self.assertEqual(replacement.prepayment_amount, 2000)
        self.assertEqual(Booking.objects.count(), 3)
        report = self.client.get(reverse("owner_statistics"))
        self.assertEqual(report.context["receipts"], {"count": 1, "total": 2000})
        self.assertEqual(self.client.post(url, {"action": "refund"}).status_code, 409)

    def test_late_transfer_refund_is_recorded_once(self):
        expired = self.booking(expires=timezone.now() - timedelta(minutes=1))
        Booking.objects.filter(pk=expired.pk).update(created_at=timezone.now() - timedelta(minutes=31))
        self.client.force_login(self.owner)
        url = reverse("owner_late_transfer", args=[expired.reference])
        payment = {"action": "record", "amount": 2000, "reason": "Поздний перевод"}
        self.assertEqual(self.client.post(url, payment).status_code, 302)
        self.assertEqual(self.client.post(url, {"action": "refund"}).status_code, 302)
        resolved_at = expired.late_transfer.resolved_at
        self.assertEqual(self.client.post(url, {"action": "refund"}).status_code, 302)
        expired.refresh_from_db()
        self.assertTrue(expired.late_transfer.refunded)
        self.assertEqual(expired.late_transfer.resolved_at, resolved_at)
        self.assertContains(self.client.get(url), "Возврат записан")
        self.assertEqual(Booking.objects.count(), 1)

    def test_late_prepayment_does_not_restore_hold(self):
        expired = self.booking(expires=timezone.now() - timedelta(seconds=1))
        current = self.booking()
        self.client.force_login(self.owner)
        response = self.client.post(reverse("owner_booking", args=[expired.reference]), {"amount": 1000})
        self.assertContains(response, "Резерв истёк", status_code=409)
        for booking in (expired, current):
            booking.refresh_from_db()
            self.assertEqual(booking.status, Booking.Status.HOLD)
            self.assertIsNone(booking.prepayment_amount)

    def test_reschedule_rechecks_dates_and_keeps_prepayment(self):
        booking = self.booking(status=Booking.Status.CONFIRMED)
        booking.prepayment_amount = 2000
        booking.save(update_fields=["prepayment_amount"])
        self.client.force_login(self.owner)
        url = reverse("owner_change_dates", args=[booking.reference])
        new_start = booking.check_in + timedelta(days=5)
        dates = {"check_in": new_start.isoformat(),
                 "check_out": (new_start + timedelta(days=2)).isoformat()}
        preview = self.client.post(url, dates)
        self.assertContains(preview, "Новая стоимость")
        quote = preview.context["quote"]
        conflict = self.booking(arrival=new_start)
        self.assertContains(self.client.post(url, {"quote": quote}), "На новые даты уже есть", status_code=409)
        booking.refresh_from_db()
        self.assertNotEqual(booking.check_in, new_start)
        conflict.delete()
        for _ in range(2):
            self.assertEqual(self.client.post(url, {"quote": quote}).status_code, 302)
        booking.refresh_from_db()
        self.assertEqual(booking.check_in, new_start)
        self.assertEqual(booking.prepayment_amount, 2000)
        change = booking.date_changes.get()
        self.assertEqual(change.changed_by, self.owner)
        self.assertEqual(change.new_total, booking.total_price)
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(url, {"quote": quote}).status_code, 404)

    def test_future_booking_cannot_be_checked_out(self):
        future = self.booking(
            status=Booking.Status.CONFIRMED, arrival=timezone.localdate() + timedelta(days=2),
        )
        self.client.force_login(self.owner)
        self.client.post(self.action(future, "checkout"))
        future.refresh_from_db()
        self.assertEqual(future.status, Booking.Status.CONFIRMED)
        self.assertFalse(CleaningTask.objects.exists())

    def test_deposit_operations_reconcile_in_report_and_do_not_pay_for_stay(self):
        booking = self.booking(status=Booking.Status.CONFIRMED)
        booking.prepayment_amount = 1000
        booking.prepaid_at = timezone.now()
        booking.save(update_fields=["prepayment_amount", "prepaid_at"])
        url = reverse("owner_add_deposit_movement", args=[booking.reference])
        deposit = {"kind": "received", "amount": 3000, "note": "", "request_key": uuid4()}
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(url, deposit).status_code, 404)
        self.client.force_login(self.owner)
        detail = reverse("owner_booking", args=[booking.reference])
        self.assertContains(self.client.get(detail), "Записать операцию по залогу")
        self.assertRedirects(self.client.post(url, deposit), detail)
        self.assertRedirects(self.client.post(url, deposit), detail)
        self.assertEqual(booking.deposit_movements.count(), 1)
        booking.deposit_movements.update(recorded_at=timezone.now() - timedelta(days=1))
        self.assertEqual(booking.amount_due, 5500)
        self.assertEqual(booking.deposit_balance, 3000)

        self.assertEqual(self.client.post(self.action(booking, "checkout")).status_code, 302)
        self.assertEqual(self.client.post(self.action(booking, "cleaned")).status_code, 302)
        refund = {**deposit, "kind": "refunded", "request_key": uuid4()}
        self.assertEqual(self.client.post(url, {**refund, "amount": 3001}).status_code, 409)
        retain = {**deposit, "kind": "retained", "amount": 700, "request_key": uuid4()}
        self.assertEqual(self.client.post(url, retain).status_code, 400)
        self.assertRedirects(self.client.post(url, {**retain, "note": "Повреждён замок"}), detail)
        self.assertRedirects(self.client.post(url, {**refund, "amount": 1000}), detail)
        self.assertEqual(booking.deposit_balance, 1300)
        self.assertEqual(booking.amount_due, 5500)
        self.assertContains(self.client.get(detail), "Повреждён замок")
        anonymize = reverse("owner_anonymize_guest", args=[booking.reference])
        self.assertEqual(self.client.post(anonymize, {"confirmed": "yes"}).status_code, 409)

        today = timezone.localdate()
        period = {"date_from": today, "date_to": today}
        statistics = reverse("owner_statistics")
        report = self.client.get(statistics, period)
        self.assertEqual(report.context["receipts"], {"count": 1, "total": 1000})
        self.assertEqual([amount for _, amount in report.context["deposits"]], [0, 1000, 700, 1300])
        response = self.client.get(statistics, {**period, "format": "csv"})
        rows = list(csv.DictReader(StringIO(b"".join(response.streaming_content).decode("utf-8-sig"))))
        self.assertEqual([int(row["Значение"]) for row in rows if row["Раздел"] == "Залоги"],
                         [0, 1000, 700, 1300])
        export = reverse("owner_download_export", args=[self.cottage.organization_id, "deposits"])
        response = self.client.get(export)
        rows = list(csv.DictReader(StringIO(b"".join(response.streaming_content).decode("utf-8-sig"))))
        self.assertEqual([row["Операция"] for row in rows], ["Получение", "Удержание", "Возврат"])
        self.assertRedirects(
            self.client.post(url, {**refund, "amount": 1300, "request_key": uuid4()}), detail,
        )
        self.assertEqual(booking.deposit_balance, 0)
        self.assertRedirects(self.client.post(anonymize, {"confirmed": "yes"}), detail)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(export).status_code, 404)

    def test_owner_report_csv_matches_selected_period_and_current_balance(self):
        today = timezone.localdate()
        selected_day = today - timedelta(days=1)
        recorded_at = timezone.make_aware(datetime.combine(selected_day, time(12)))
        older = recorded_at - timedelta(days=1)
        booking = self.booking(status=Booking.Status.CONFIRMED, arrival=selected_day)
        booking.prepayment_amount = 1000
        booking.prepaid_at = recorded_at
        booking.save(update_fields=["prepayment_amount", "prepaid_at"])
        BookingPayment.objects.create(
            booking=booking, amount=250, method=BookingPayment.Method.CASH,
            request_key=uuid4(), recorded_by=self.owner,
        )
        cancelled = self.booking(status=Booking.Status.CANCELLED, arrival=selected_day)
        refund = LateTransfer.objects.create(
            booking=cancelled, amount=400, reason="Тест", resolved_at=recorded_at,
        )
        LateTransfer.objects.filter(pk=refund.pk).update(recorded_at=older)
        statistics = reverse("owner_statistics")
        period = {"date_from": selected_day.isoformat(), "date_to": selected_day.isoformat()}
        self.client.force_login(self.owner)
        page = self.client.get(statistics, period)
        self.assertContains(page, "Скачать CSV")
        self.assertEqual(page.context["receipts"], {"count": 1, "total": 1000})
        self.assertEqual(page.context["occupancy"]["available"], 1)
        self.assertEqual(page.context["occupancy"]["booked"], 1)
        cash_totals = dict(page.context["cash_totals"])
        self.assertEqual(list(cash_totals.values()), [400, 600, 5250])
        with self.assertNumQueries(10):
            report = pilot_report(
                Cottage.objects.filter(pk=self.cottage.pk), date_from=selected_day, date_to=selected_day,
            )
        self.assertEqual(report["receipts"], page.context["receipts"])
        self.assertEqual(report["cash_totals"], page.context["cash_totals"])
        response = self.client.get(statistics, {**period, "format": "csv"})
        csv_report = list(csv.DictReader(StringIO(b"".join(response.streaming_content).decode("utf-8-sig"))))
        for row in csv_report:
            if row["Показатель"] in cash_totals:
                self.assertEqual(int(row["Значение"]), cash_totals.pop(row["Показатель"]))
        self.assertEqual(cash_totals, {})
        self.assertIn({"Раздел": "Загрузка", "Показатель": "Доступные ночи", "Значение": "1"}, csv_report)
        self.assertEqual(self.client.get(statistics, {"date_from": selected_day, "format": "csv"}).status_code, 400)

        current = self.client.get(statistics, {"date_from": today, "date_to": today})
        self.assertEqual(current.context["occupancy"]["available"], 0)
        self.assertIsNone(current.context["occupancy"]["last_night"])
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(statistics, period).context["receipts"], {"count": 0, "total": 0})

    def test_occupancy_excludes_closed_nights_and_counts_reopening_by_local_date(self):
        now = timezone.now()
        today = timezone.localdate(now)
        for status, start, end in (
            (Booking.Status.CONFIRMED, -9, -7),
            (Booking.Status.COMPLETED, -7, -5),
            (Booking.Status.HOLD, -11, -10),
            (Booking.Status.CANCELLED, -13, -12),
        ):
            booking = self.booking(status=status, arrival=today + timedelta(days=start))
            booking.check_out = today + timedelta(days=end)
            booking.save(update_fields=["check_out"])

        for start, end, reopened_at in (
            (-5, -2, None),
            (-4, 4, now - timedelta(days=1)),
            (-38, -20, now - timedelta(days=31)),
            (0, 2, None),
        ):
            CottageBlock.objects.create(
                cottage=self.cottage,
                check_in=today + timedelta(days=start), check_out=today + timedelta(days=end),
                reason=CottageBlock.Reason.MAINTENANCE, reopened_at=reopened_at,
            )

        def add_cottage(organization, slug, *, demo=False):
            return Cottage.objects.create(
                organization=organization, name=slug, slug=slug, location="Test",
                weekday_price=5000, weekend_price=5000, is_demo=demo,
            )

        add_cottage(self.cottage.organization, "test-report-demo", demo=True)
        other_organization = Membership.objects.get(user=self.other).organization
        foreign_cottage = add_cottage(other_organization, "test-report-other")
        CottageBlock.objects.create(
            cottage=foreign_cottage, check_in=today - timedelta(days=1), check_out=today,
            reason=CottageBlock.Reason.PERSONAL,
        )

        self.client.force_login(self.owner)
        statistics = reverse("owner_statistics")
        report = self.client.get(statistics)
        self.assertContains(report, "Ночи закрыты владельцем")
        self.assertEqual(report.context["occupancy"], {
            "start": today - timedelta(days=30), "last_night": today - timedelta(days=1),
            "available": 26, "booked": 4, "closed": 4, "rate": 15.4,
        })
        self.assertEqual(self.client.get(statistics, {"demo": "1"}).context["occupancy"]["available"], 56)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(statistics).context["occupancy"]["available"], 29)

    def test_closed_dates_block_guest_and_manual_bookings_and_can_be_reopened(self):
        self.client.force_login(self.owner)
        url = reverse("owner_calendar_blocks")
        manual = self.manual_data()
        data = {key: manual[key] for key in ("cottage", "check_in", "check_out")}
        data["reason"] = CottageBlock.Reason.MAINTENANCE
        for _ in range(2):
            self.assertEqual(self.client.post(url, data).status_code, 302)
        block = CottageBlock.objects.get()
        self.assertContains(self.client.get(reverse("owner_calendar")), "Закрыто")
        storefront = reverse("storefront", args=[self.cottage.slug])
        fields = {key: manual[key] for key in ("check_in", "check_out", "guest_name", "guest_phone", "request_key")}
        self.assertContains(self.client.post(storefront, fields), "закрыл часть выбранных дат", status_code=409)
        self.assertEqual(self.client.post(reverse("owner_add_booking"), manual).status_code, 409)
        reopen = reverse("owner_reopen_block", args=[block.pk])
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(reopen).status_code, 404)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(reopen).status_code, 302)
        self.assertEqual(self.client.post(storefront, fields).status_code, 303)
        self.assertEqual(self.client.post(url, data).status_code, 409)

    def test_dashboard_completes_cleaning_once_while_telegram_is_unavailable(self):
        self.assertEqual(link_chat(issue_invite(self.cleaner.pk), 500), self.cottage.organization.name)
        booking = self.booking(status=Booking.Status.CONFIRMED)
        self.booking(status=Booking.Status.CONFIRMED)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(self.action(booking, "checkout")).status_code, 302)
        task = CleaningTask.objects.get(booking=booking)
        notice = claim_notice()
        self.assertIsNotNone(notice)
        home = reverse("owner_home")
        detail = reverse("owner_booking", args=[booking.reference])
        pending = self.client.get(home, {"cleaning": "pending"})
        self.assertEqual(list(pending.context["page"].object_list), [booking])
        self.assertContains(self.client.get(detail), "Отметить уборку завершённой")

        self.client.force_login(self.other)
        self.assertEqual(list(self.client.get(home, {"cleaning": "pending"}).context["page"].object_list), [])
        self.assertEqual(self.client.post(self.action(booking, "cleaned")).status_code, 404)

        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(self.action(booking, "cleaned")).status_code, 302)
        task.refresh_from_db()
        completed_at = task.done_at
        self.assertIsNotNone(completed_at)
        self.assertContains(self.client.get(home, {"cleaning": "pending"}), "Нет задач, ожидающих уборки")
        self.assertContains(self.client.get(detail), "Уборка завершена")

        bot = Mock(send_message=AsyncMock())
        async_to_sync(send_notice)(bot, notice)
        bot.send_message.assert_not_awaited()
        callback = Mock(
            data=f"cleaning:{task.pk}", answer=AsyncMock(),
            message=Mock(chat=Mock(id=500), edit_reply_markup=AsyncMock()),
        )
        async_to_sync(complete_task)(callback)
        task.refresh_from_db()
        self.assertEqual(task.done_at, completed_at)
        self.assertEqual(
            ProductEvent.objects.filter(booking=booking, name=ProductEvent.Name.CLEANING_COMPLETED).count(), 1,
        )

    def test_task_queue_shows_confirmed_deadline_and_keeps_cleaning_separate_from_readiness(self):
        today = timezone.localdate()
        booking = self.booking(status=Booking.Status.COMPLETED, arrival=today - timedelta(days=1))
        task = CleaningTask.objects.create(booking=booking, cleaner=self.cleaner)
        self.booking(status=Booking.Status.HOLD, arrival=today)
        arrival = self.booking(status=Booking.Status.CONFIRMED, arrival=today + timedelta(days=1))
        promise = Promise.objects.create(
            booking=arrival, kind=Promise.Kind.CLEANLINESS, title="Чистота", due_at=timezone.now() + timedelta(days=1),
        )
        Resource.objects.create(
            cottage=self.cottage, organization=self.cottage.organization,
            name=self.cottage.name, kind=Resource.Kind.COTTAGE, cleaning_minutes=65, inspection_minutes=20,
        )
        queue = reverse("owner_tasks")
        self.client.force_login(self.other)
        self.assertContains(self.client.get(queue), "Открытых задач нет.")
        self.assertEqual(self.client.post(self.action(booking, "start-cleaning")).status_code, 404)
        self.client.force_login(self.cleaner.user)
        self.assertEqual(self.client.get(queue).status_code, 404)

        manager = get_user_model().objects.create_user(username="task-manager")
        Membership.objects.create(organization=self.cottage.organization, user=manager, role=Membership.Role.MANAGER)
        self.client.force_login(manager)
        page = self.client.get(queue)
        self.assertContains(page, "Закончить к")
        self.assertContains(page, "13:40")
        self.assertContains(page, "65 мин")
        self.assertEqual(page.context["rows"][0][1].deadline_at.date(), arrival.check_in)

        start = self.action(booking, "start-cleaning")
        self.assertRedirects(self.client.post(start, {"return_to": "tasks"}), queue)
        task.refresh_from_db()
        started_at = task.started_at
        self.assertEqual(task.status, CleaningTask.Status.IN_PROGRESS)
        self.assertRedirects(self.client.post(start, {"return_to": "tasks"}), queue)
        task.refresh_from_db()
        self.assertEqual(task.started_at, started_at)
        self.assertContains(self.client.get(queue), "В работе")
        self.assertRedirects(self.client.post(self.action(booking, "cleaned"), {"return_to": "tasks"}), queue)
        self.assertContains(self.client.get(queue), "Открытых задач нет.")
        self.assertContains(self.client.get(queue, {"status": "completed"}), self.cottage.name)
        self.assertNotContains(self.client.get(reverse("owner_booking", args=[booking.reference])), "Домик готов к заезду.")
        promise.refresh_from_db()
        self.assertEqual(promise.state, Promise.State.PLANNED)

    def test_telegram_task_list_and_start_are_scoped_to_assigned_active_cleaner(self):
        Membership.objects.filter(pk=self.cleaner.pk).update(telegram_chat_id=500)
        task = CleaningTask.objects.create(booking=self.booking(status=Booking.Status.COMPLETED), cleaner=self.cleaner)
        other_task = CleaningTask.objects.create(booking=self.booking(status=Booking.Status.COMPLETED))
        message = Mock(chat=Mock(id=500), answer=AsyncMock())
        async_to_sync(list_tasks)(message, Mock(args=None))
        args, kwargs = message.answer.await_args
        self.assertIn(f"#{task.pk} {self.cottage.name}", args[0])
        self.assertNotIn(f"#{other_task.pk} {self.cottage.name}", args[0])
        self.assertNotIn(task.booking.guest_phone, args[0])
        keyboard = kwargs["reply_markup"]
        self.assertEqual(keyboard.inline_keyboard[0][1].callback_data, f"clean-start:{task.pk}")

        callback = Mock(
            data=f"clean-start:{task.pk}", answer=AsyncMock(),
            message=Mock(chat=Mock(id=501), reply_markup=keyboard, edit_reply_markup=AsyncMock()),
        )
        async_to_sync(begin_task)(callback)
        callback.answer.assert_awaited_with("Задача недоступна.", show_alert=True)
        task.refresh_from_db()
        self.assertIsNone(task.started_at)
        callback.message.chat.id = 500
        async_to_sync(begin_task)(callback)
        task.refresh_from_db()
        self.assertIsNotNone(task.started_at)
        self.assertIsNone(task.done_at)
        updated = callback.message.edit_reply_markup.await_args.kwargs["reply_markup"]
        self.assertEqual(updated.inline_keyboard[0][0].callback_data, f"cleaning:{task.pk}")

        Membership.objects.filter(pk=self.cleaner.pk).update(telegram_chat_id=None)
        callback.answer.reset_mock()
        async_to_sync(begin_task)(callback)
        callback.answer.assert_awaited_with("Задача недоступна.", show_alert=True)
        message.answer.reset_mock()
        async_to_sync(list_tasks)(message, Mock(args=None))
        message.answer.assert_awaited_once_with("У вас нет открытых задач.")

    def test_checkout_notices_and_telegram_callback(self):
        self.client.force_login(self.owner)
        booking = self.booking(status=Booking.Status.CONFIRMED)
        for _ in range(2):
            self.assertEqual(self.client.post(self.action(booking, "checkout")).status_code, 302)
        task = CleaningTask.objects.get(booking=booking)
        self.assertEqual(TelegramNotice.objects.filter(booking=booking).count(), 1)
        self.assertIsNone(claim_notice())

        self.assertEqual(link_chat(issue_invite(self.cleaner.pk), 500), self.cottage.organization.name)
        claimed = claim_notice()
        self.assertIsNotNone(claimed)
        self.assertIsNone(claim_notice())
        bot = Mock(send_message=AsyncMock())
        async_to_sync(send_notice)(bot, claimed)
        args, kwargs = bot.send_message.await_args
        self.assertEqual(args[0], 500)
        self.assertEqual(kwargs["reply_markup"].inline_keyboard[0][0].callback_data, f"cleaning:{task.pk}")
        acknowledge_notice(claimed)

        callback = Mock(
            data=f"cleaning:{task.pk}", answer=AsyncMock(),
            message=Mock(chat=Mock(id=501), edit_reply_markup=AsyncMock()),
        )
        async_to_sync(complete_task)(callback)
        callback.answer.assert_awaited_with("Задача недоступна.", show_alert=True)
        task.refresh_from_db()
        self.assertIsNone(task.done_at)
        callback.message.chat.id = 500
        async_to_sync(complete_task)(callback)
        task.refresh_from_db()
        completed_at = task.done_at
        self.assertIsNotNone(completed_at)
        async_to_sync(complete_task)(callback)
        task.refresh_from_db()
        self.assertEqual(task.done_at, completed_at)
        self.assertContains(
            self.client.get(reverse("owner_booking", args=[booking.reference])),
            "Уборка завершена",
        )

    def test_incident_photo_requires_assignment_and_current_organization_access(self):
        booking = self.booking(status=Booking.Status.COMPLETED)
        task = CleaningTask.objects.create(booking=booking, cleaner=self.cleaner)
        self.cleaner.telegram_chat_id = 500
        self.cleaner.save(update_fields=["telegram_chat_id"])
        data = BytesIO()
        Image.new("RGB", (8, 8), "white").save(data, "JPEG", exif=b"Exif\x00\x00")

        async def download(size, *, destination, timeout):
            destination.write(data.getvalue())

        bot = Mock(download=AsyncMock(side_effect=download))
        message = Mock(
            message_id=42, caption=f"#{task.pk} Сломан замок",
            photo=[Mock(file_size=len(data.getvalue()))], answer=AsyncMock(),
        )
        message.chat.id = 501
        async_to_sync(report_incident)(message, bot)
        bot.download.assert_not_awaited()
        message.chat.id = 500
        bot.download.side_effect = lambda size, *, destination, timeout: destination.write(b"bad image")
        async_to_sync(report_incident)(message, bot)
        self.assertFalse(CleaningIncident.objects.exists())
        bot.download.side_effect = download
        async_to_sync(report_incident)(message, bot)
        async_to_sync(report_incident)(message, bot)
        incident = CleaningIncident.objects.get(task=task)
        self.assertEqual(incident.comment, "Сломан замок")
        with Image.open(BytesIO(incident.photo)) as photo:
            self.assertEqual(photo.format, "JPEG")
            self.assertNotIn("exif", photo.info)

        task.done_at = timezone.now()
        task.save(update_fields=["done_at"])
        bot.download.reset_mock()
        message.message_id = 43
        async_to_sync(report_incident)(message, bot)
        bot.download.assert_not_awaited()

        detail = reverse("owner_booking", args=[booking.reference])
        self.client.force_login(self.owner)
        page = self.client.get(detail)
        self.assertContains(page, "Сломан замок")
        _, token = page.context["incident_history"][0]
        photo_url = reverse("owner_incident_photo", args=[token])
        response = self.client.get(photo_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, bytes(incident.photo))
        self.assertEqual(response["Content-Type"], "image/jpeg")
        self.assertIn("no-store", response["Cache-Control"])
        with patch("django.core.signing.time.time", return_value=timezone.now().timestamp() + PHOTO_LINK_SECONDS + 1):
            self.assertEqual(self.client.get(photo_url).status_code, 404)

        manager = Membership.objects.create(
            organization=self.cottage.organization,
            user=get_user_model().objects.create_user(username="incident-manager"),
            role=Membership.Role.MANAGER,
        )
        self.client.force_login(manager.user)
        self.assertEqual(self.client.get(photo_url).status_code, 404)
        _, manager_token = self.client.get(detail).context["incident_history"][0]
        manager_url = reverse("owner_incident_photo", args=[manager_token])
        self.assertEqual(self.client.get(manager_url).status_code, 200)
        manager.role = Membership.Role.CLEANER
        manager.save(update_fields=["role"])
        self.assertEqual(self.client.get(manager_url).status_code, 404)

        for user in (self.other, self.cleaner.user):
            self.client.force_login(user)
            token = signing.dumps([incident.pk, user.pk], salt=PHOTO_LINK_SALT)
            self.assertEqual(self.client.get(reverse("owner_incident_photo", args=[token])).status_code, 404)

    def test_manager_of_empty_organization_is_directed_to_its_owner(self):
        organization = Organization.objects.create(name="Empty", slug="empty")
        user = get_user_model().objects.create_user(username="empty-manager")
        Membership.objects.create(organization=organization, user=user, role=Membership.Role.MANAGER)
        self.client.force_login(user)
        home_url = reverse("owner_home")
        manual_booking_url = reverse("owner_add_booking")
        home = self.client.get(home_url)
        self.assertContains(home, "Попросите владельца добавить объект")
        self.assertNotContains(home, reverse("owner_add_cottage"))
        self.assertNotContains(home, manual_booking_url)
        self.assertRedirects(self.client.get(manual_booking_url), home_url)

    def test_manager_can_operate_own_bookings_but_cannot_manage_telegram(self):
        membership = Membership.objects.create(
            organization=self.cottage.organization,
            user=get_user_model().objects.create_user(username="manager"),
            role=Membership.Role.MANAGER,
        )
        booking = self.booking()
        other_cottage = Cottage.objects.create(
            organization=Membership.objects.get(user=self.other).organization,
            name="Чужой домик", slug="other-test-cottage", location="Иссык-Куль",
            weekday_price=5000, weekend_price=5000,
        )
        other_booking = self.booking()
        other_booking.cottage = other_cottage
        other_booking.save(update_fields=["cottage"])

        self.client.force_login(membership.user)
        home = self.client.get(reverse("owner_home"))
        self.assertContains(home, self.cottage.name)
        self.assertNotContains(home, other_cottage.name)
        self.assertNotContains(home, reverse("owner_telegram"))
        for name in ("owner_calendar", "owner_statistics", "owner_add_booking", "owner_calendar_blocks"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 200)
        detail = reverse("owner_booking", args=[booking.reference])
        other_detail = reverse("owner_booking", args=[other_booking.reference])
        self.assertEqual(self.client.post(other_detail, {"amount": 2000}).status_code, 404)
        self.assertEqual(self.client.post(detail, {"amount": 2000}).status_code, 302)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.CONFIRMED)
        self.assertEqual(self.client.get(reverse("owner_telegram")).status_code, 404)
        self.assertEqual(self.client.post(reverse("owner_telegram"), {
            "membership": self.cleaner.pk, "action": "disconnect",
        }).status_code, 404)

        membership.role = Membership.Role.CLEANER
        membership.save(update_fields=["role"])
        self.assertEqual(self.client.get(detail).status_code, 404)
        self.assertEqual(self.client.post(self.action(booking, "cancel")).status_code, 404)

    def test_telegram_invites_and_notices_check_current_role(self):
        token = issue_invite(self.owner_member.pk)
        self.owner_member.telegram_chat_id = 500
        self.owner_member.role = Membership.Role.MANAGER
        self.owner_member.save(update_fields=["telegram_chat_id", "role"])
        self.assertIsNone(link_chat(token, 501))
        booking = self.booking()
        notice = TelegramNotice.objects.create(
            booking=booking, recipient=self.owner_member, kind=TelegramNotice.Kind.HOLD_CREATED,
        )
        self.assertIsNone(claim_notice())
        notice.refresh_from_db()
        self.assertEqual(notice.attempts, 0)

    def test_owner_can_revoke_invite_and_disconnect_telegram(self):
        self.assertEqual(link_chat(issue_invite(self.cleaner.pk), 500), self.cottage.organization.name)
        pending = issue_invite(self.cleaner.pk)
        booking = self.booking(status=Booking.Status.COMPLETED)
        task = CleaningTask.objects.create(booking=booking, cleaner=self.cleaner)
        url = reverse("owner_telegram")
        member = {"membership": self.cleaner.pk}

        self.client.force_login(self.other)
        for action in ("revoke", "disconnect"):
            self.assertEqual(self.client.post(url, {**member, "action": action}).status_code, 404)
        self.cleaner.refresh_from_db()
        self.assertEqual(self.cleaner.telegram_chat_id, 500)

        self.client.force_login(self.owner)
        self.assertContains(self.client.get(url), "Отозвать ссылку")
        self.assertRedirects(self.client.post(url, {**member, "action": "revoke"}), url)
        self.assertIsNone(link_chat(pending, 501))
        self.cleaner.refresh_from_db()
        self.assertEqual(self.cleaner.telegram_chat_id, 500)

        pending = issue_invite(self.cleaner.pk)
        self.assertContains(self.client.get(url), "Отключить Telegram")
        self.assertRedirects(self.client.post(url, {**member, "action": "disconnect"}), url)
        self.assertIsNone(link_chat(pending, 501))
        self.cleaner.refresh_from_db()
        self.assertIsNone(self.cleaner.telegram_chat_id)
        with self.assertRaises(CleaningTask.DoesNotExist):
            finish_cleaning_in_telegram(task.pk, 500)
        task.refresh_from_db()
        self.assertIsNone(task.done_at)

    def test_delivery_log_requeues_failed_notices_only_for_eligible_recipients(self):
        self.assertTrue(link_chat(issue_invite(self.cleaner.pk), 500))
        self.client.force_login(self.owner)
        booking = self.booking(status=Booking.Status.CONFIRMED)
        self.assertEqual(self.client.post(self.action(booking, "checkout")).status_code, 302)
        notice = TelegramNotice.objects.get(booking=booking)
        notice.attempts = MAX_ATTEMPTS - 1
        notice.save(update_fields=["attempts"])
        claimed = claim_notice()
        with patch("bookings.notifications.sentry_sdk.capture_message") as capture:
            with self.captureOnCommitCallbacks(execute=True):
                retry_notice(claimed, 30, error=TelegramNotice.DeliveryError.RATE_LIMIT)
            capture.assert_called_once_with("Telegram notification attempts exhausted", level="error")
        notice.refresh_from_db()
        self.assertIsNotNone(notice.failed_at)
        self.assertEqual(notice.attempts, MAX_ATTEMPTS)

        journal = reverse("owner_telegram_delivery")
        retry_url = reverse("owner_retry_telegram_delivery", args=[notice.pk])
        page = self.client.get(journal)
        self.assertContains(page, "Ограничение частоты Telegram")
        self.assertContains(page, "Повторить доставку")

        self.client.force_login(self.other)
        self.assertNotContains(self.client.get(journal), booking.cottage.name)
        self.assertEqual(self.client.post(retry_url).status_code, 404)

        self.client.force_login(self.owner)
        self.cleaner.telegram_chat_id = None
        self.cleaner.save(update_fields=["telegram_chat_id"])
        self.assertRedirects(self.client.post(retry_url), journal)
        notice.refresh_from_db()
        self.assertIsNotNone(notice.failed_at)

        self.assertTrue(link_chat(issue_invite(self.cleaner.pk), 501))
        self.assertRedirects(self.client.post(retry_url), journal)
        self.assertRedirects(self.client.post(retry_url), journal)
        notice.refresh_from_db()
        self.assertIsNone(notice.failed_at)
        self.assertEqual(notice.attempts, MAX_ATTEMPTS)
        acknowledge_notice(claimed)
        next_try = claim_notice()
        self.assertEqual(next_try.attempts, MAX_ATTEMPTS + 1)

        bot = Mock(send_message=AsyncMock())
        self.assertTrue(async_to_sync(send_notice)(bot, next_try))
        self.assertEqual(bot.send_message.await_args.args[0], 501)
        acknowledge_notice(next_try)
        self.assertContains(self.client.get(journal), "Отправлено")

    def test_owner_notification_retries_and_invites_are_single_use(self):
        stale = issue_invite(self.owner_member.pk)
        fresh = issue_invite(self.owner_member.pk)
        self.assertIsNone(link_chat(stale, 600))
        self.assertTrue(link_chat(fresh, 600))
        self.assertIsNone(link_chat(fresh, 601))
        expired = issue_invite(self.cleaner.pk)
        TelegramInvite.objects.filter(membership=self.cleaner).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        self.assertIsNone(link_chat(expired, 601))

        today = timezone.localdate()
        booking = reserve(
            self.cottage.pk, request_key=uuid4(), check_in=today,
            check_out=today + timedelta(days=1), guest_name="Демо", guest_phone="+0000000000",
        )
        notice = claim_notice()
        self.assertEqual(notice.booking_id, booking.pk)
        self.assertEqual(notice.recipient.telegram_chat_id, 600)
        retry_notice(notice)
        notice.refresh_from_db()
        self.assertIsNone(notice.sent_at)
        self.assertGreater(notice.next_attempt_at, timezone.now())
        self.assertIsNone(claim_notice())


class OwnerConvenienceTests(TestCase):
    def test_whatsapp_number_adds_the_kyrgyz_code_to_local_numbers(self):
        from .templatetags.guest_text import whatsapp_number

        self.assertEqual(whatsapp_number("0700 123 456"), "996700123456")
        self.assertEqual(whatsapp_number("700-123-456"), "996700123456")
        self.assertEqual(whatsapp_number("+996 555 12 34 56"), "996555123456")
        self.assertEqual(whatsapp_number("+7 701 123 45 67"), "77011234567")
        self.assertEqual(whatsapp_number("12345"), "")

    def test_manifest_lets_the_cabinet_open_like_an_app(self):
        response = self.client.get(reverse("app_manifest"))

        self.assertEqual(response["Content-Type"], "application/manifest+json")
        self.assertEqual(response.json()["start_url"], "/owner/")
        self.assertEqual(response.json()["display"], "standalone")


class OwnerBookingListTests(OwnerWorkflowTests.__base__):
    setUpTestData = classmethod(OwnerWorkflowTests.setUpTestData.__func__)
    booking = OwnerWorkflowTests.booking

    def test_search_and_upcoming_filter(self):
        today = timezone.localdate()
        past = self.booking(status=Booking.Status.CONFIRMED, arrival=today - timedelta(days=5))
        soon = self.booking(status=Booking.Status.CONFIRMED, arrival=today + timedelta(days=3))
        tonight = self.booking(status=Booking.Status.CONFIRMED, arrival=today)
        expired = self.booking(arrival=today + timedelta(days=1), expires=timezone.now() - timedelta(minutes=1))
        Booking.objects.filter(pk=soon.pk).update(guest_name="Айгуль", guest_phone="0700 123 456")
        self.client.force_login(self.owner)

        upcoming = self.client.get(reverse("owner_home"), {"show": "upcoming"})
        names = [booking.pk for booking in upcoming.context["page"]]
        self.assertEqual(names, [tonight.pk, soon.pk])
        self.assertNotIn(past.pk, names)
        self.assertNotIn(expired.pk, names)
        self.assertContains(upcoming, "Заезд сегодня")

        by_name = self.client.get(reverse("owner_home"), {"q": "айгуль"})
        self.assertEqual([booking.pk for booking in by_name.context["page"]], [soon.pk])
        by_phone = self.client.get(reverse("owner_home"), {"q": "123 456"})
        self.assertEqual([booking.pk for booking in by_phone.context["page"]], [soon.pk])
        nothing = self.client.get(reverse("owner_home"), {"q": "Нурбек"})
        self.assertContains(nothing, "ничего не нашлось")

    def test_booking_page_offers_whatsapp(self):
        booking = self.booking(status=Booking.Status.CONFIRMED)
        Booking.objects.filter(pk=booking.pk).update(guest_phone="0555 12 34 56")
        self.client.force_login(self.owner)

        self.assertContains(self.client.get(reverse("owner_booking", args=[booking.reference])), "https://wa.me/996555123456")

    def test_today_tiles_count_and_holds_filter(self):
        today = timezone.localdate()
        arriving = self.booking(status=Booking.Status.CONFIRMED, arrival=today)
        leaving = self.booking(status=Booking.Status.CONFIRMED, arrival=today - timedelta(days=1))
        hold = self.booking(arrival=today + timedelta(days=4))
        self.booking(arrival=today + timedelta(days=5), expires=timezone.now() - timedelta(minutes=1))
        self.client.force_login(self.owner)

        page = self.client.get(reverse("owner_home"))
        summary = page.context["summary"]
        self.assertEqual([b.pk for b in summary.arrivals], [arriving.pk])
        self.assertEqual([b.pk for b in summary.departures], [leaving.pk])
        self.assertEqual([b.pk for b in summary.holds], [hold.pk])
        self.assertContains(page, "Ждут предоплату")

        holds = self.client.get(reverse("owner_home"), {"show": "holds"})
        self.assertEqual([b.pk for b in holds.context["page"]], [hold.pk])

    def test_guest_can_download_the_stay_for_a_calendar(self):
        booking = self.booking(status=Booking.Status.CONFIRMED, arrival=timezone.localdate() + timedelta(days=3))
        page = self.client.get(reverse("reservation", args=[booking.reference]))
        url = reverse("reservation_calendar", args=[booking.reference])
        self.assertContains(page, url)

        response = self.client.get(url)
        self.assertEqual(response["Content-Type"], "text/calendar; charset=utf-8")
        body = response.content.decode()
        self.assertIn(f"DTSTART;VALUE=DATE:{booking.check_in:%Y%m%d}\r\n", body)
        self.assertIn(f"DTEND;VALUE=DATE:{booking.check_out:%Y%m%d}\r\n", body)
        self.assertIn("SUMMARY:Отдых: Домик", body)

        Booking.objects.filter(pk=booking.pk).update(status=Booking.Status.CANCELLED)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_whatsapp_button_carries_a_ready_message(self):
        from urllib.parse import parse_qs, urlsplit

        booking = self.booking(status=Booking.Status.CONFIRMED)
        Booking.objects.filter(pk=booking.pk).update(guest_phone="0555 12 34 56", guest_name="Айгуль")
        self.client.force_login(self.owner)
        page = self.client.get(reverse("owner_booking", args=[booking.reference])).content.decode()
        href = page.split('class="whatsapp-link" href="', 1)[1].split('"', 1)[0].replace("&amp;", "&")
        text = parse_qs(urlsplit(href).query)["text"][0]
        self.assertTrue(href.startswith("https://wa.me/996555123456?text="))
        self.assertIn("Здравствуйте, Айгуль!", text)
        self.assertIn(f"/reservation/{booking.reference}/", text)

    def test_guest_sees_the_owner_contact_only_on_a_live_booking(self):
        Cottage.objects.filter(pk=self.cottage.pk).update(contact_phone="0555 12 34 56")
        booking = self.booking(status=Booking.Status.CONFIRMED)
        page = self.client.get(reverse("reservation", args=[booking.reference]))
        self.assertContains(page, 'href="tel:+996555123456"')
        self.assertContains(page, "https://wa.me/996555123456?text=")
        self.assertContains(page, "Связаться с владельцем")

        Booking.objects.filter(pk=booking.pk).update(status=Booking.Status.CANCELLED)
        page = self.client.get(reverse("reservation", args=[booking.reference]))
        self.assertNotContains(page, "Связаться с владельцем")

    def test_owner_sets_a_guest_phone_and_bad_numbers_are_refused(self):
        from .forms import CottageSettingsForm

        base = {
            "weekday_price": 5000, "weekend_price": 6000, "is_published": "on",
            "requested_prepayment_amount": "", "prepayment_instructions": "",
        }
        good = CottageSettingsForm({**base, "contact_phone": " +996  555 123 456 "}, instance=self.cottage)
        self.assertTrue(good.is_valid(), good.errors)
        self.assertEqual(good.cleaned_data["contact_phone"], "+996 555 123 456")
        for bad in ("12345", "звоните мне", "+996 555 123 456 789 000"):
            self.assertFalse(CottageSettingsForm({**base, "contact_phone": bad}, instance=self.cottage).is_valid(), bad)
        self.assertTrue(CottageSettingsForm({**base, "contact_phone": ""}, instance=self.cottage).is_valid())

    def test_storefront_link_preview_names_the_place_and_price(self):
        Cottage.objects.filter(pk=self.cottage.pk).update(is_published=True)
        self.cottage.refresh_from_db()
        page = self.client.get(reverse("storefront", args=[self.cottage.slug]), HTTP_HOST="localhost")
        url = f"http://localhost{reverse('storefront', args=[self.cottage.slug])}"
        self.assertContains(page, f'<meta property="og:url" content="{url}">', html=False)
        self.assertContains(page, f'<link rel="canonical" href="{url}">', html=False)
        self.assertContains(page, 'content="http://localhost/static/', html=False)
        self.assertContains(page, "сом за ночь")

    def test_free_weekends_skip_taken_nights(self):
        from datetime import date

        from .availability import free_weekends

        monday = date(2027, 3, 1)
        busy = {"busy": ["2027-03-06", "2027-03-12"]}
        self.assertEqual(free_weekends(busy, monday), [
            (date(2027, 3, 19), date(2027, 3, 21)),
            (date(2027, 3, 26), date(2027, 3, 28)),
            (date(2027, 4, 2), date(2027, 4, 4)),
        ])
        friday = date(2027, 3, 5)
        self.assertEqual(free_weekends({"busy": []}, friday, count=1), [(friday, date(2027, 3, 7))])

    def test_storefront_offers_free_weekend_chips(self):
        Cottage.objects.filter(pk=self.cottage.pk).update(is_published=True)
        page = self.client.get(reverse("storefront", args=[self.cottage.slug]))
        weekends = page.context["weekends"]
        self.assertEqual(len(weekends), 3)
        check_in, check_out, price = weekends[0]
        self.assertEqual(price, 2 * self.cottage.weekend_price)
        self.assertEqual(check_in.weekday(), 4)
        self.assertContains(page, f'data-check-in="{check_in:%Y-%m-%d}" data-check-out="{check_out:%Y-%m-%d}"')

    def test_storefront_keeps_dates_from_the_link_only_when_bookable(self):
        Cottage.objects.filter(pk=self.cottage.pk).update(is_published=True)
        url = reverse("storefront", args=[self.cottage.slug])
        start = timezone.localdate() + timedelta(days=20)
        query = {"check_in": f"{start:%Y-%m-%d}", "check_out": f"{start + timedelta(days=2):%Y-%m-%d}"}
        page = self.client.get(url, query)
        self.assertContains(page, f'value="{start:%Y-%m-%d}"')

        self.booking(status=Booking.Status.CONFIRMED, arrival=start)
        self.assertNotContains(self.client.get(url, query), f'value="{start:%Y-%m-%d}"')
        for bad in ({"check_in": "2020-01-01", "check_out": "2020-01-03"}, {"check_in": "zzz", "check_out": "1"}):
            self.assertEqual(self.client.get(url, bad).status_code, 200)

    def test_expired_reserve_offers_the_same_dates_while_free(self):
        Cottage.objects.filter(pk=self.cottage.pk).update(is_published=True)
        start = timezone.localdate() + timedelta(days=15)
        lapsed = self.booking(arrival=start, expires=timezone.now() - timedelta(minutes=5))
        page = self.client.get(reverse("reservation", args=[lapsed.reference]))
        self.assertContains(page, "Забронировать эти даты снова")
        self.assertContains(page, f"check_in={start:%Y-%m-%d}&amp;check_out=")

        self.booking(status=Booking.Status.CONFIRMED, arrival=start)
        page = self.client.get(reverse("reservation", args=[lapsed.reference]))
        self.assertNotContains(page, "Забронировать эти даты снова")

    def test_live_reserve_shows_time_left_in_the_list(self):
        self.booking(arrival=timezone.localdate() + timedelta(days=9), expires=timezone.now() + timedelta(hours=2, minutes=5))
        self.client.force_login(self.owner)
        page = self.client.get(reverse("owner_home"), {"show": "holds"})
        self.assertContains(page, 'class="booking-today hold-left"')
        self.assertContains(page, "ещё 2 ч ")

    def test_time_left_is_short_and_translated(self):
        from django.utils import translation

        from .templatetags.guest_text import time_left

        now = timezone.now()
        self.assertEqual(time_left(now - timedelta(minutes=1)), "")
        with translation.override("ru"):
            self.assertEqual(time_left(now + timedelta(minutes=40, seconds=30)), "40 мин")
            self.assertEqual(time_left(now + timedelta(days=3, hours=4, seconds=30)), "3 дн 4 ч")
        with translation.override("ky"):
            self.assertEqual(time_left(now + timedelta(hours=11, minutes=57, seconds=30)), "11 саат 57 мүн")

    def test_live_reserve_card_offers_a_prepayment_reminder(self):
        from urllib.parse import parse_qs, urlsplit

        booking = self.booking(arrival=timezone.localdate() + timedelta(days=6), expires=timezone.now() + timedelta(hours=3))
        Booking.objects.filter(pk=booking.pk).update(guest_phone="0555 12 34 56", requested_prepayment_amount=3000)
        self.client.force_login(self.owner)
        page = self.client.get(reverse("owner_booking", args=[booking.reference])).content.decode()
        href = page.split('class="whatsapp-link whatsapp-remind" href="', 1)[1].split('"', 1)[0].replace("&amp;", "&")
        text = parse_qs(urlsplit(href).query)["text"][0]
        self.assertIn("Предоплата 3 000 сом", text.replace("\xa0", " "))
        self.assertIn(f"/reservation/{booking.reference}/", text)

        Booking.objects.filter(pk=booking.pk).update(status=Booking.Status.CONFIRMED)
        page = self.client.get(reverse("owner_booking", args=[booking.reference]))
        self.assertNotContains(page, "Напомнить о предоплате")

    def test_storefront_has_a_share_button(self):
        Cottage.objects.filter(pk=self.cottage.pk).update(is_published=True)
        page = self.client.get(reverse("storefront", args=[self.cottage.slug]))
        self.assertContains(page, "data-page-share")

    def test_calendar_month_view_covers_the_whole_month(self):
        self.client.force_login(self.owner)
        later = timezone.localdate().replace(day=1) + timedelta(days=200)
        booking = self.booking(status=Booking.Status.CONFIRMED, arrival=later.replace(day=10))
        page = self.client.get(reverse("owner_calendar"), {"view": "month", "start": later.isoformat()})
        days = page.context["days"]
        self.assertEqual(days[0], later.replace(day=1))
        self.assertEqual((days[-1] + timedelta(days=1)).day, 1)
        self.assertContains(page, reverse("owner_booking", args=[booking.reference]))
        self.assertContains(page, 'aria-current="page">Месяц')

    def test_calendar_year_view_counts_taken_nights_per_month(self):
        self.client.force_login(self.owner)
        first = timezone.localdate().replace(day=1)
        stay_month = (first + timedelta(days=100)).replace(day=1)
        Booking.objects.create(
            cottage=self.cottage, request_key=uuid4(), guest_name="Гость года", guest_phone="+0000000000",
            check_in=stay_month.replace(day=5), check_out=stay_month.replace(day=8), total_price=1,
            status=Booking.Status.CONFIRMED, hold_expires_at=timezone.now(),
        )
        page = self.client.get(reverse("owner_calendar"), {"view": "year"})
        (cottage, months), = page.context["year_rows"]
        self.assertEqual(len(months), 12)
        item = next(month for month in months if month["month"] == stay_month)
        self.assertEqual((item["taken"], item["stays"]), (3, 1))
        self.assertEqual(item["ticks"][4:8], ["confirmed", "confirmed", "confirmed", "free"])
        self.assertContains(page, f"view=month&amp;start={stay_month:%Y-%m-%d}")
        self.assertEqual(self.client.get(reverse("owner_calendar"), {"view": "nope", "start": "bad"}).status_code, 200)
        self.assertEqual(self.client.get(reverse("owner_calendar"), {"view": "year", "start": "9999-12-31"}).status_code, 200)

    def test_calendar_year_view_lists_objects_and_shows_one(self):
        self.client.force_login(self.owner)
        second = Cottage.objects.create(
            organization=self.cottage.organization, name="Баня-домик", slug="second-cottage",
            weekday_price=5000, weekend_price=6000,
        )
        foreign = Cottage.objects.create(
            organization=Organization.objects.get(slug="other"), name="Чужой", slug="foreign-cottage",
            weekday_price=5000, weekend_price=6000,
        )
        first = self.client.get(reverse("owner_calendar"), {"view": "year"})
        self.assertEqual([cottage for cottage, _ in first.context["year_objects"]], [second, self.cottage])
        self.assertEqual(first.context["year_selected"][0], second)
        self.assertContains(first, 'class="year-cottage"', count=1)
        self.assertContains(first, f"cottage={self.cottage.pk}")

        chosen = self.client.get(reverse("owner_calendar"), {"view": "year", "cottage": self.cottage.pk})
        self.assertEqual(chosen.context["year_selected"][0], self.cottage)
        self.assertContains(chosen, f'<input type="hidden" name="cottage" value="{self.cottage.pk}">', html=True)
        # Someone else's object or junk falls back to the first in the list.
        for value in (foreign.pk, "x", "-1"):
            page = self.client.get(reverse("owner_calendar"), {"view": "year", "cottage": value})
            self.assertEqual(page.context["year_selected"][0], second)

    def test_help_page_explains_every_section(self):
        self.client.force_login(self.owner)
        page = self.client.get(reverse("owner_help"))
        self.assertContains(page, "Как пользоваться Bosogo")
        for anchor in ("help-bookings", "help-calendar", "help-tasks", "help-statistics", "help-setup", "help-telegram"):
            self.assertContains(page, f'id="{anchor}"')
        self.assertContains(self.client.get(reverse("owner_home")), reverse("owner_help"))
        self.assertContains(self.client.get(reverse("owner_statistics")), 'class="section-lead"')
        self.client.force_login(self.cleaner.user)
        self.assertEqual(self.client.get(reverse("owner_help")).status_code, 404)

    def test_statistics_shows_bookings_ahead_by_month(self):
        self.client.force_login(self.owner)
        first = timezone.localdate().replace(day=1)
        stay_month = (first + timedelta(days=70)).replace(day=1)
        Booking.objects.create(
            cottage=self.cottage, request_key=uuid4(), guest_name="Гость вперёд", guest_phone="+0000000000",
            check_in=stay_month.replace(day=3), check_out=stay_month.replace(day=5), total_price=9000,
            status=Booking.Status.CONFIRMED, hold_expires_at=timezone.now(),
        )
        page = self.client.get(reverse("owner_statistics"))
        ahead = page.context["ahead"]
        self.assertEqual(len(ahead["rows"]), 12)
        row = next(item for item in ahead["rows"] if item["month"] == stay_month)
        self.assertEqual(row["confirmed"], 2)
        self.assertEqual((ahead["nights"], ahead["stays"], ahead["revenue"]), (2, 1, 9000))
        self.assertContains(page, "Брони вперёд")
        self.assertContains(page, f"view=month&amp;start={stay_month:%Y-%m-%d}")

    def test_booking_card_lists_what_happened_in_order(self):
        self.client.force_login(self.owner)
        expired = self.booking(expires=timezone.now() - timedelta(minutes=1))
        Booking.objects.filter(pk=expired.pk).update(created_at=timezone.now() - timedelta(minutes=31))
        page = self.client.get(reverse("owner_booking", args=[expired.reference]))
        kinds = [event["kind"] for event in page.context["timeline"]]
        self.assertEqual(kinds, ["created", "expired"])
        self.assertContains(page, "История брони")
        self.assertContains(page, "Резерв истёк без предоплаты")
        confirmed = self.booking(status=Booking.Status.CONFIRMED)
        BookingPayment.objects.create(
            booking=confirmed, request_key=uuid4(), amount=1500, method=BookingPayment.Method.CASH, recorded_by=self.owner,
        )
        page = self.client.get(reverse("owner_booking", args=[confirmed.reference]))
        self.assertIn("supplement", [event["kind"] for event in page.context["timeline"]])
        self.assertContains(page, "Внесено 1\xa0500 сом · Наличные")
