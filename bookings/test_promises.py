from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from os import environ
from threading import Barrier
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import urlsplit
from uuid import uuid4

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.db import IntegrityError, connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .management.commands.seed_bosogo_demo import DEMO_GUESTS
from .models import (
    Booking, BookingTermsVersion, CleaningTask, Cottage, Evidence, Incident, IncidentImpact, IncidentRecovery,
    Membership, Organization, ProductEvent, Promise, RecoveryOffer, Resource,
    ResourceReservation, TelegramNotice,
)
from .notifications import acknowledge_notice, claim_notice
from .promises import Slot, alternative_slots, cottage_resource, evaluate_booking_request, local_time, within_weekly_hours
from .services import (
    BookingRejected, confirm_prepayment, date_change_quote, date_change_snapshot, record_late_transfer,
    reschedule_booking, reserve, resolve_late_transfer,
)
from .templatetags.guest_text import money
from .telegram import send_notice, show_outage, staff_outage


class PromiseEngineTests(TransactionTestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Общие услуги", slug="resources")
        self.owner = get_user_model().objects.create_user(username="owner")
        Membership.objects.create(organization=self.org, user=self.owner, role=Membership.Role.OWNER)
        self.a = self.cottage("a")
        self.b = self.cottage("b")
        self.c = self.cottage("c")
        self.sauna = Resource.objects.create(organization=self.org, name="S1", kind=Resource.Kind.SAUNA)
        self.backup = Resource.objects.create(organization=self.org, name="S2", kind=Resource.Kind.SAUNA)
        self.day = timezone.localdate() + timedelta(days=1)
        self.out = self.day + timedelta(days=1)
        self.slot = Slot(self.sauna, local_time(self.day, 19), local_time(self.day, 21))

    def cottage(self, slug):
        return Cottage.objects.create(
            organization=self.org, name=slug, slug=slug, location="Демо",
            weekday_price=6500, weekend_price=8500, is_published=True,
        )

    def hold(self, cottage, slot=None):
        return reserve(
            cottage.pk, check_in=self.day, check_out=self.out, guest_count=4,
            guest_name="Демо", guest_phone="+0000000000", request_key=uuid4(),
            services=(slot or self.slot,),
        )

    def test_guest_passport_shows_live_statuses_with_a_time_limited_link(self):
        booking = self.hold(self.a)
        owner_url = reverse("owner_booking", args=[booking.reference])
        self.client.force_login(self.owner)
        self.assertNotContains(self.client.get(owner_url), "Ссылка на паспорт для гостя")
        confirm_prepayment(self.owner.pk, booking.reference, 1000)

        url = urlsplit(self.client.get(owner_url).context["guest_passport"]).path
        guest = Client()
        response = guest.get(url)
        self.assertContains(response, "Паспорт брони")
        self.assertContains(response, self.sauna.name)
        self.assertNotContains(response, booking.guest_phone)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response["Referrer-Policy"], "strict-origin")
        self.assertEqual(response["X-Robots-Tag"], "noindex, nofollow")
        self.assertEqual(guest.get(reverse("guest_passport", args=[booking.reference])).status_code, 404)
        self.assertEqual(guest.get(url.rstrip("/") + "bad/").status_code, 404)
        self.assertEqual(guest.post(url).status_code, 409)

        self.client.post(reverse("owner_incidents"), {
            "resource": self.sauna.pk, "description": "Внутренний комментарий", "request_key": uuid4(),
        })
        response = guest.get(url)
        self.assertContains(response, "Заблокировано")
        self.assertNotContains(response, "Внутренний комментарий")
        with patch("django.core.signing.time.time", return_value=timezone.now().timestamp() + timedelta(days=8).total_seconds()):
            self.assertEqual(guest.get(url).status_code, 404)
        booking.status = Booking.Status.CANCELLED
        booking.save(update_fields=["status"])
        self.assertEqual(guest.get(url).status_code, 404)

    def test_passport_preserves_old_terms_and_withdraws_offers_on_date_change(self):
        booking = self.hold(self.a)
        confirm_prepayment(self.owner.pk, booking.reference, 1000)
        booking.refresh_from_db()
        self.assertEqual(booking.terms_versions.get().reason, BookingTermsVersion.Reason.CONFIRMED)
        booking.terms_versions.all().delete()  # A booking confirmed before terms history was added.
        self.client.force_login(self.owner)
        owner_url = reverse("owner_booking", args=[booking.reference])
        url = urlsplit(self.client.get(owner_url).context["guest_passport"]).path
        self.assertContains(Client().get(url), self.sauna.name)
        self.assertFalse(booking.terms_versions.exists())

        self.client.post(reverse("owner_incidents"), {
            "resource": self.sauna.pk, "description": "Сбой", "request_key": uuid4(),
        })
        incident = Incident.objects.get(resource=self.sauna)
        original = booking.resource_reservations.get(resource=self.sauna)
        offer_url = reverse("owner_recover_incident", args=[incident.pk, original.pk])
        _, choice = self.client.get(offer_url).context["options"][0]
        self.client.post(offer_url, {"action": "propose", "choice": choice})
        offer = RecoveryOffer.objects.get()
        self.assertEqual(Client().post(url, {"offer_id": offer.pk}).status_code, 303)
        self.client.post(reverse("owner_resolve_incident", args=[incident.pk]))

        new_checkout = booking.check_out + timedelta(days=1)
        args = {
            "check_in": booking.check_in,
            "check_out": new_checkout,
            "old": date_change_snapshot(booking),
            "quoted_total": date_change_quote(booking, booking.check_in, new_checkout),
        }
        for _ in range(2):
            reschedule_booking(self.owner.pk, booking.reference, **args)
        before, after = booking.terms_versions.order_by("number")
        self.assertEqual((before.number, before.reason, before.check_out, before.total_price),
                         (1, BookingTermsVersion.Reason.BASELINE, booking.check_out, booking.total_price))
        self.assertEqual((after.number, after.reason, after.check_out, after.total_price),
                         (2, BookingTermsVersion.Reason.DATES, new_checkout, args["quoted_total"]))
        self.assertEqual(before.service_slots, after.service_slots)
        offer.refresh_from_db()
        self.assertIsNotNone(offer.superseded_at)
        self.assertEqual(self.client.post(offer_url, {"action": "apply_offer", "offer_id": offer.pk}).status_code, 409)
        self.assertEqual(Client().post(url, {"offer_id": offer.pk}).status_code, 409)
        passport = Client().get(url)
        self.assertContains(passport, "Предыдущие условия")
        self.assertContains(passport, "Текущие условия · версия 2")
        self.assertContains(passport, f"{money(before.total_price)} сом")
        self.assertContains(passport, f"{money(after.total_price)} сом")

    def test_guest_accepts_only_the_current_offer_for_their_booking(self):
        booking = self.hold(self.a)
        other = self.hold(self.b, Slot(self.backup, self.slot.start_at + timedelta(hours=3),
                                      self.slot.end_at + timedelta(hours=3)))
        for row in (booking, other):
            confirm_prepayment(self.owner.pk, row.reference, 1000)
        self.client.force_login(self.owner)
        self.client.post(reverse("owner_incidents"), {
            "resource": self.sauna.pk, "description": "Сбой", "request_key": uuid4(),
        })
        incident = Incident.objects.get(resource=self.sauna)
        original = booking.resource_reservations.get(resource=self.sauna)
        owner_url = reverse("owner_recover_incident", args=[incident.pk, original.pk])
        options = self.client.get(owner_url).context["options"]
        _, choice = options[0]
        self.assertEqual(self.client.post(owner_url, {"action": "propose", "choice": choice}).status_code, 302)
        offer = RecoveryOffer.objects.get()
        old_data = {"action": "apply_offer", "offer_id": offer.pk}
        self.assertEqual(self.client.post(owner_url, old_data).status_code, 409)
        guest_url = urlsplit(self.client.get(owner_url).context["passport_url"]).path
        other_url = urlsplit(self.client.get(reverse("owner_booking", args=[other.reference])).context["guest_passport"]).path
        guest = Client(enforce_csrf_checks=True)
        self.assertContains(guest.get(guest_url), "Согласиться на этот слот")
        self.assertEqual(guest.post(guest_url, {"offer_id": offer.pk}).status_code, 403)
        csrf = guest.cookies["csrftoken"].value
        self.assertEqual(guest.post(other_url, {"offer_id": offer.pk, "csrfmiddlewaretoken": csrf}).status_code, 409)
        self.assertEqual(guest.post(guest_url, {"offer_id": offer.pk, "csrfmiddlewaretoken": csrf}).status_code, 303)
        offer.refresh_from_db()
        accepted_at = offer.accepted_at
        self.assertIsNotNone(accepted_at)
        self.assertEqual(guest.post(guest_url, {"offer_id": offer.pk, "csrfmiddlewaretoken": csrf}).status_code, 303)
        offer.refresh_from_db()
        self.assertEqual(offer.accepted_at, accepted_at)
        self.assertFalse(IncidentRecovery.objects.exists())

        next_slot, next_choice = options[1]
        self.assertEqual(self.client.post(owner_url, {"action": "propose", "choice": next_choice}).status_code, 302)
        new = RecoveryOffer.objects.get(superseded_at__isnull=True)
        RecoveryOffer.objects.filter(pk=new.pk).update(expires_at=timezone.now())
        self.assertEqual(guest.post(guest_url, {"offer_id": new.pk, "csrfmiddlewaretoken": csrf}).status_code, 409)
        RecoveryOffer.objects.filter(pk=new.pk).update(expires_at=new.expires_at)
        self.assertEqual(self.client.post(owner_url, old_data).status_code, 409)
        self.assertEqual(guest.post(guest_url, {"offer_id": offer.pk, "csrfmiddlewaretoken": csrf}).status_code, 409)
        self.assertEqual(guest.post(guest_url, {"offer_id": new.pk, "csrfmiddlewaretoken": csrf}).status_code, 303)
        competing = self.hold(self.c, next_slot)
        data = {"action": "apply_offer", "offer_id": new.pk}
        self.assertEqual(self.client.post(owner_url, data).status_code, 409)
        competing.resource_reservations.update(status=ResourceReservation.Status.EXPIRED)
        self.assertEqual(self.client.post(owner_url, data).status_code, 302)
        self.assertEqual(self.client.post(owner_url, data).status_code, 302)
        self.assertEqual(IncidentRecovery.objects.get().offer, new)
        before, after = booking.terms_versions.order_by("number")
        self.assertEqual(before.service_slots[0]["name"], self.sauna.name)
        self.assertEqual(after.service_slots[0]["name"], self.backup.name)
        self.assertEqual(before.total_price, after.total_price)
        self.assertEqual(after.reason, BookingTermsVersion.Reason.REPLACEMENT)
        passport = guest.get(guest_url)
        self.assertContains(passport, "Согласованные изменения")
        self.assertContains(passport, "Текущие условия · версия 2")

    def test_outage_replacement_requires_consent_and_rechecks_availability(self):
        guest = Client()
        storefront = reverse("storefront", args=[self.a.slug])
        submission = {
            "check_in": self.day, "check_out": self.out, "guest_count": 4,
            "guest_name": "Демо", "guest_phone": "+0000000000", "request_key": uuid4(),
            "service_resource": self.sauna.pk,
            "service_start": self.slot.start_at.isoformat(), "service_end": self.slot.end_at.isoformat(),
        }
        created = guest.post(storefront, submission)
        self.assertEqual(created.status_code, 303)
        booking = Booking.objects.get(cottage=self.a)
        confirm_prepayment(self.owner.pk, booking.reference, 1000)
        booking.refresh_from_db()
        original = booking.resource_reservations.get(resource=self.sauna)
        original_total = booking.total_price
        promise = booking.promises.get(kind=Promise.Kind.SAUNA)
        promise_version = promise.version
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(reverse("owner_incidents"), {
            "resource": self.sauna.pk, "description": "Сбой", "request_key": uuid4(),
        }).status_code, 302)
        incident = Incident.objects.get(resource=self.sauna)
        url = reverse("owner_recover_incident", args=[incident.pk, original.pk])
        report = self.client.get(url)
        self.assertContains(report, "Применить согласованную замену")
        proposed, token = report.context["options"][0]
        self.assertEqual(proposed.resource, self.backup)
        data = {"choice": token, "consent_note": "Гость подтвердил в разговоре"}
        self.assertEqual(self.client.post(url, data).status_code, 400)
        self.assertEqual(self.client.post(url, {**data, "approved": "on", "choice": token + "bad"}).status_code, 400)
        self.assertFalse(IncidentRecovery.objects.exists())

        outsider_org = Organization.objects.create(name="Foreign", slug="recovery-foreign")
        outsider = get_user_model().objects.create_user(username="recovery-outsider")
        Membership.objects.create(organization=outsider_org, user=outsider, role=Membership.Role.OWNER)
        self.client.force_login(outsider)
        self.assertEqual(self.client.post(url, {**data, "approved": "on"}).status_code, 404)
        self.client.force_login(self.owner)
        competing = self.hold(self.b, proposed)
        self.assertEqual(self.client.post(url, {**data, "approved": "on"}).status_code, 409)
        self.assertFalse(IncidentRecovery.objects.exists())
        original.refresh_from_db()
        self.assertEqual(original.status, ResourceReservation.Status.CONFIRMED)
        # Simulate losing that competing hold before the owner confirms the replacement.
        booking_slots = competing.resource_reservations.filter(status=ResourceReservation.Status.HELD)
        booking_slots.update(status=ResourceReservation.Status.EXPIRED)
        expected = reverse("owner_incident", args=[incident.pk])
        for _ in range(2):
            self.assertRedirects(self.client.post(url, {**data, "approved": "on"}), expected)
        recovery = IncidentRecovery.objects.get()
        self.assertEqual(recovery.applied_by, self.owner)
        self.assertEqual(recovery.consent_note, data["consent_note"])
        self.assertEqual(recovery.replacement.resource, self.backup)
        self.assertContains(self.client.get(expected), "Гость подтвердил в разговоре")
        original.refresh_from_db()
        booking.refresh_from_db()
        promise.refresh_from_db()
        self.assertEqual(original.status, ResourceReservation.Status.CANCELLED)
        self.assertEqual(booking.total_price, original_total)
        self.assertEqual(booking.prepayment_amount, 1000)
        self.assertEqual(promise.version, promise_version + 1)
        self.assertEqual(set(promise.resources.values_list("pk", flat=True)), {self.backup.pk})
        self.assertIsNone(incident.resolved_at)

        repeated = guest.post(storefront, submission)
        self.assertEqual(repeated.status_code, 303)
        self.assertEqual(repeated["Location"], created["Location"])
        changed = guest.post(storefront, {**submission, "service_resource": self.backup.pk})
        self.assertEqual(changed.status_code, 409)
        self.assertEqual(Booking.objects.filter(cottage=self.a).count(), 1)
        self.assertEqual(IncidentRecovery.objects.count(), 1)

    def test_staff_reports_assigned_resource_from_telegram_once(self):
        cleaner = Membership.objects.create(
            organization=self.org, user=get_user_model().objects.create_user(username="telegram-staff"),
            role=Membership.Role.CLEANER, telegram_chat_id=500,
        )
        self.a.cleaner = cleaner
        self.a.save(update_fields=["cleaner"])
        room = cottage_resource(self.a)
        other_room = cottage_resource(self.b)
        staff = Resource.objects.create(
            organization=self.org, name="Test staff resource", kind=Resource.Kind.STAFF,
            staff_member=cleaner,
        )
        Membership.objects.filter(user=self.owner).update(telegram_chat_id=501)
        booking = self.hold(self.a)
        answer = AsyncMock()
        message = Mock(chat=Mock(id=500), message_id=101, answer=answer)

        async_to_sync(staff_outage)(message, Mock(args=None))
        resources = answer.await_args.args[0]
        self.assertIn(f"#{room.pk} {room.name}", resources)
        self.assertIn(f"#{staff.pk} {staff.name}", resources)
        self.assertNotIn(f"#{other_room.pk} {other_room.name}", resources)
        self.assertNotIn(f"#{self.sauna.pk} {self.sauna.name}", resources)
        for denied in (other_room, self.sauna):
            async_to_sync(staff_outage)(message, Mock(args=f"{denied.pk} Not assigned"))
            answer.assert_awaited_with("Ресурс недоступен.")
        self.assertFalse(Incident.objects.exists())

        command = Mock(args=f"{room.pk} Broken lock")
        async_to_sync(staff_outage)(message, command)
        async_to_sync(staff_outage)(message, command)
        incident = Incident.objects.get()
        self.assertEqual(incident.resource, room)
        self.assertEqual(incident.reported_by, cleaner.user)
        self.assertEqual(incident.description, "Broken lock")
        self.assertIsNone(incident.expected_end)
        self.assertTrue(incident.impacts.filter(reservation__booking=booking).exists())
        self.assertEqual(TelegramNotice.objects.filter(incident=incident).count(), 1)
        self.client.force_login(self.owner)
        detail = reverse("owner_incident", args=[incident.pk])
        self.assertContains(self.client.get(detail), "Broken lock")

        cleaner.telegram_chat_id = None
        cleaner.save(update_fields=["telegram_chat_id"])
        async_to_sync(staff_outage)(message, Mock(args=f"{staff.pk} Cannot work"))
        answer.assert_awaited_with("Ресурс недоступен.")
        self.assertEqual(Incident.objects.count(), 1)

    def test_shared_sauna_outage_links_both_bookings_and_invalidates_evidence(self):
        first = self.hold(self.a)
        second = self.hold(self.b, Slot(self.sauna, local_time(self.day, 21), local_time(self.day, 23)))
        for booking in (first, second):
            confirm_prepayment(self.owner.pk, booking.reference, 1000)
        promise = first.promises.get(kind=Promise.Kind.SAUNA)
        self.client.force_login(self.owner)
        check_url = reverse("owner_promise_check", args=[first.reference, promise.pk])
        graph = reverse("owner_booking_promises", args=[first.reference])
        report_url = reverse("owner_incidents")
        with patch("django.utils.timezone.now", return_value=local_time(self.day, 15)) as now:
            def check():
                return self.client.post(check_url, {
                    "action": "record", "version": promise.version, "request_key": uuid4(), "checked": "on",
                })

            self.assertEqual(check().status_code, 302)
            self.assertContains(self.client.get(graph), "Готово")
            now.return_value += timedelta(minutes=5)
            outage = {
                "resource": self.sauna.pk, "description": "Неисправна печь", "request_key": uuid4(),
                "expected_end": local_time(self.day, 23).isoformat(),
            }
            report = self.client.post(report_url, outage)
            self.assertEqual(report.status_code, 302)
            self.assertEqual(self.client.post(report_url, outage)["Location"], report["Location"])
            incident = Incident.objects.get()
            self.assertEqual(incident.impacts.count(), 2)
            self.assertSetEqual(
                set(incident.impacts.values_list("reservation__booking_id", flat=True)), {first.pk, second.pk},
            )
            self.assertContains(self.client.get(report["Location"]), "Затронутые брони и обещания")
            self.assertContains(self.client.get(graph), "Ресурс затронут открытым инцидентом")
            self.assertContains(check(), "Сначала устраните инцидент", status_code=409)
            self.assertEqual(Booking.objects.filter(status=Booking.Status.CONFIRMED).count(), 2)
            late = Slot(self.sauna, local_time(self.day, 23), local_time(self.out, 1))
            result = evaluate_booking_request(
                cottage=self.c, check_in=self.day, check_out=self.out, services=(late,),
            )
            self.assertNotIn("RESOURCE_INCIDENT", dict(result.reasons))
            cancellation = reverse("owner_resolve_incident", args=[incident.pk])
            now.return_value += timedelta(minutes=5)
            self.assertEqual(self.client.post(cancellation).status_code, 302)
            incident.refresh_from_db()
            resolved_at = incident.resolved_at
            now.return_value += timedelta(minutes=5)
            self.assertEqual(self.client.post(cancellation).status_code, 302)
            incident.refresh_from_db()
            self.assertEqual(incident.resolved_at, resolved_at)
            self.assertContains(self.client.get(graph), "После инцидента нужна повторная проверка")
            self.assertEqual(check().status_code, 302)
            self.assertContains(self.client.get(graph), "Готово")
            self.assertEqual(promise.evidence.count(), 2)

    def test_open_ended_outage_stops_new_reserves_and_is_scoped_to_owner(self):
        hold = self.hold(self.a)
        self.client.force_login(self.owner)
        response = self.client.post(reverse("owner_incidents"), {
            "resource": self.sauna.pk, "description": "Неизвестен срок ремонта", "request_key": uuid4(),
        })
        self.assertEqual(response.status_code, 302)
        with self.assertRaisesMessage(BookingRejected, "закрыт из-за инцидента"):
            confirm_prepayment(self.owner.pk, hold.reference, 1000)
        pending = Slot(self.sauna, local_time(self.day, 22), local_time(self.day, 23))
        with self.assertRaisesMessage(BookingRejected, "закрыт из-за инцидента"):
            self.hold(self.b, pending)
        self.assertEqual(Booking.objects.count(), 1)
        self.assertContains(self.owner_page(hold), "Ресурс затронут открытым инцидентом")

        other = get_user_model().objects.create_user(username="incident-outsider")
        org = Organization.objects.create(name="Чужая", slug="incident-outsider")
        Membership.objects.create(organization=org, user=other, role=Membership.Role.OWNER)
        self.client.force_login(other)
        self.assertEqual(self.client.get(response["Location"]).status_code, 404)
        self.assertEqual(self.client.post(reverse("owner_resolve_incident", args=[Incident.objects.get().pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse("owner_incidents"), {
            "resource": self.sauna.pk, "description": "Чужой ресурс", "request_key": uuid4(),
        }).status_code, 400)

    def test_incident_notice_deduplicates_and_checks_telegram_owner_access(self):
        first = self.hold(self.a)
        self.hold(self.b, Slot(self.sauna, local_time(self.day, 21), local_time(self.day, 23)))
        ownership = Membership.objects.get(user=self.owner)
        ownership.telegram_chat_id = 500
        ownership.save(update_fields=["telegram_chat_id"])
        Membership.objects.create(
            organization=self.org, user=get_user_model().objects.create_user(username="incident-cleaner"),
            role=Membership.Role.CLEANER, telegram_chat_id=501,
        )
        self.client.force_login(self.owner)
        report = reverse("owner_incidents")
        data = {"resource": self.sauna.pk, "request_key": uuid4(), "description": "Неисправна печь"}
        for _ in range(2):
            self.assertEqual(self.client.post(report, data).status_code, 302)
        incident = Incident.objects.get()
        notice = claim_notice()
        self.assertEqual(TelegramNotice.objects.count(), 1)
        self.assertEqual(notice.kind, TelegramNotice.Kind.INCIDENT_OPENED)
        self.assertEqual(notice.recipient, ownership)
        self.assertEqual(notice.incident, incident)
        bot = Mock(send_message=AsyncMock())
        self.assertTrue(async_to_sync(send_notice)(bot, notice))
        args, kwargs = bot.send_message.await_args
        self.assertEqual(args[0], 500)
        self.assertIn("Затронуто броней: 2", args[1])
        self.assertEqual(kwargs["reply_markup"].inline_keyboard[0][0].callback_data, f"outage:{incident.pk}")
        acknowledge_notice(notice)
        self.assertIsNone(claim_notice())
        self.assertContains(self.client.get(reverse("owner_telegram_delivery")), "Сбой ресурса")

        callback = Mock(
            data=f"outage:{incident.pk}", message=Mock(chat=Mock(id=501)), answer=AsyncMock(), bot=bot,
        )
        bot.send_message.reset_mock()
        async_to_sync(show_outage)(callback)
        callback.answer.assert_awaited_with("Инцидент недоступен.", show_alert=True)
        bot.send_message.assert_not_awaited()
        callback.message.chat.id = 500
        async_to_sync(show_outage)(callback)
        self.assertIn(f"• {self.a.name}", bot.send_message.await_args.args[1])
        self.assertNotIn(first.guest_phone, bot.send_message.await_args.args[1])
        ownership.telegram_chat_id = None
        ownership.save(update_fields=["telegram_chat_id"])
        bot.send_message.reset_mock()
        async_to_sync(show_outage)(callback)
        bot.send_message.assert_not_awaited()

    def test_pending_incident_notice_is_skipped_once_resolved(self):
        Membership.objects.filter(user=self.owner).update(telegram_chat_id=500)
        self.client.force_login(self.owner)
        response = self.client.post(reverse("owner_incidents"), {
            "resource": self.sauna.pk, "description": "Проверка очереди", "request_key": uuid4(),
        })
        self.assertEqual(response.status_code, 302)
        notice = claim_notice()
        self.assertIsNotNone(notice)
        resolved = reverse("owner_resolve_incident", args=[notice.incident_id])
        self.assertEqual(self.client.post(resolved).status_code, 302)
        bot = Mock(send_message=AsyncMock())
        self.assertFalse(async_to_sync(send_notice)(bot, notice))
        bot.send_message.assert_not_awaited()
        acknowledge_notice(notice, sent=False)
        notice.refresh_from_db()
        self.assertIsNotNone(notice.skipped_at)

    def test_confirm_works_and_unavailable_resource_is_rechecked(self):
        booking = self.hold(self.a)
        self.assertEqual(booking.resource_reservations.count(), 2)
        self.assertEqual(booking.promises.count(), 3)
        self.sauna.is_active = False
        self.sauna.save(update_fields=["is_active"])
        with self.assertRaises(BookingRejected):
            confirm_prepayment(self.owner.pk, booking.reference, 1000)
        self.assertEqual(Booking.objects.get(pk=booking.pk).status, Booking.Status.HOLD)
        self.sauna.is_active = True
        self.sauna.save(update_fields=["is_active"])
        confirm_prepayment(self.owner.pk, booking.reference, 1000)
        self.assertEqual(booking.resource_reservations.filter(status="confirmed").count(), 2)
        self.assertContains(self.owner_page(booking), "Баня")

    def owner_page(self, booking):
        self.client.force_login(self.owner)
        return self.client.get(reverse("owner_booking_promises", args=[booking.reference]))

    def test_late_transfer_replacement_rechecks_and_keeps_add_on(self):
        booking = self.hold(self.a)
        Booking.objects.filter(pk=booking.pk).update(hold_expires_at=timezone.now() - timedelta(minutes=1))
        record_late_transfer(self.owner.pk, booking.reference, amount=1000, reason="Оплата после резерва")
        next_day = self.day + timedelta(days=1)
        next_out = self.out + timedelta(days=1)
        self.sauna.is_active = False
        self.sauna.save(update_fields=["is_active"])
        with self.assertRaises(BookingRejected):
            resolve_late_transfer(self.owner.pk, booking.reference, check_in=next_day, check_out=next_out)
        self.assertEqual(Booking.objects.count(), 1)

        self.sauna.is_active = True
        self.sauna.save(update_fields=["is_active"])
        transfer = resolve_late_transfer(self.owner.pk, booking.reference, check_in=next_day, check_out=next_out)
        replacement = transfer.replacement
        slot = replacement.resource_reservations.get(resource=self.sauna)
        self.assertEqual((replacement.guest_count, replacement.prepayment_amount), (4, 1000))
        self.assertEqual((slot.start_at, slot.end_at, slot.status),
                         (local_time(next_day, 19), local_time(next_day, 21), ResourceReservation.Status.CONFIRMED))

    def test_busy_service_rolls_back_entire_order_and_offers_a_real_alternative(self):
        self.hold(self.a)
        result = evaluate_booking_request(cottage=self.b, check_in=self.day, check_out=self.out, services=(self.slot,))
        self.assertEqual(result.status, "INFEASIBLE")
        self.assertIn("RESOURCE_BUSY", dict(result.reasons))
        self.assertEqual(result.alternatives[0].resource, self.backup)
        with self.assertRaises(BookingRejected):
            self.hold(self.b)
        self.assertFalse(Booking.objects.filter(cottage=self.b).exists())
        self.assertEqual(ResourceReservation.objects.count(), 2)

    def test_owner_attention_links_current_issues_without_applying_changes(self):
        booking = self.hold(self.a)
        self.b.is_demo = True
        self.b.save(update_fields=["is_demo"])
        demo = self.hold(self.b, Slot(self.backup, local_time(self.day, 15), local_time(self.day, 17)))
        other_org = Organization.objects.create(name="Другая организация", slug="attention-other")
        other_cottage = self.cottage("other-attention")
        other_cottage.organization = other_org
        other_cottage.save(update_fields=["organization"])
        other_resource = Resource.objects.create(organization=other_org, name="Другая баня", kind=Resource.Kind.SAUNA)
        other_booking = self.hold(other_cottage, Slot(other_resource, self.slot.start_at, self.slot.end_at))
        Membership.objects.create(organization=other_org, user=self.owner, role=Membership.Role.MANAGER)
        for row in (booking, demo, other_booking):
            confirm_prepayment(self.owner.pk, row.reference, 1000)
        self.client.force_login(self.owner)
        attention_url = reverse("owner_attention")
        first = self.client.get(attention_url)
        self.assertEqual([row.reference for row, _ in first.context["arrival_rows"]], [booking.reference])
        self.assertEqual(
            {label for label, _, _ in first.context["arrival_rows"][0][1]},
            {"Доступ в домик", "Чистота"},
        )
        self.assertEqual(
            {row.reference for row, _ in self.client.get(attention_url, {"demo": "1"}).context["arrival_rows"]},
            {booking.reference, demo.reference},
        )
        access = booking.promises.get(kind=Promise.Kind.ACCESS)
        Evidence.objects.create(
            promise=access, promise_version=access.version, verification_policy=access.verification_policy,
            kind=Evidence.Kind.CHECKBOX, request_key=uuid4(),
            valid_until=access.due_at + timedelta(hours=1),
        )
        self.client.post(reverse("owner_incidents"), {
            "resource": self.sauna.pk, "description": "Отказ бани", "request_key": uuid4(),
        })
        incident = Incident.objects.get(resource=self.sauna)
        original = booking.resource_reservations.get(resource=self.sauna)
        replacement_url = reverse("owner_recover_incident", args=[incident.pk, original.pk])
        _, choice = self.client.get(replacement_url).context["options"][0]
        self.client.post(replacement_url, {"action": "propose", "choice": choice})
        offer = RecoveryOffer.objects.get()
        passport = urlsplit(self.client.get(replacement_url).context["passport_url"]).path
        self.assertEqual(Client().post(passport, {"offer_id": offer.pk}).status_code, 303)

        response = self.client.get(attention_url)
        self.assertContains(response, replacement_url)
        self.assertContains(response, reverse("owner_incident", args=[incident.pk]))
        self.assertIn(("Доступ в домик", "Готово", ""), response.context["arrival_rows"][0][1])
        self.assertEqual(response.context["offers"], [offer])
        self.assertFalse(IncidentRecovery.objects.exists())
        original.refresh_from_db()
        booking.refresh_from_db()
        self.assertEqual(original.status, ResourceReservation.Status.CONFIRMED)
        self.assertEqual((booking.status, booking.prepayment_amount), (Booking.Status.CONFIRMED, 1000))
        self.assertEqual(self.client.post(attention_url).status_code, 405)
        RecoveryOffer.objects.filter(pk=offer.pk).update(expires_at=timezone.now())
        self.assertEqual(self.client.get(attention_url).context["offers"], [])

        manager = get_user_model().objects.create_user(username="attention-manager")
        Membership.objects.create(organization=self.org, user=manager, role=Membership.Role.MANAGER)
        self.client.force_login(manager)
        self.assertEqual(self.client.get(attention_url).status_code, 404)

    def test_reliability_report_uses_period_current_evidence_and_owner_scope(self):
        local = self.hold(self.a)
        self.b.is_demo = True
        self.b.save(update_fields=["is_demo"])
        demo = self.hold(self.b, Slot(self.backup, local_time(self.day, 15), local_time(self.day, 17)))
        other_org = Organization.objects.create(name="Чужая организация", slug="foreign-reliability")
        foreign = self.cottage("foreign")
        foreign.organization = other_org
        foreign.save(update_fields=["organization"])
        other_sauna = Resource.objects.create(organization=other_org, name="Чужая баня", kind=Resource.Kind.SAUNA)
        other = self.hold(foreign, Slot(other_sauna, self.slot.start_at, self.slot.end_at))
        Membership.objects.create(organization=other_org, user=self.owner, role=Membership.Role.MANAGER)
        for booking in (local, demo, other):
            confirm_prepayment(self.owner.pk, booking.reference, 1000)

        self.client.force_login(self.owner)
        self.client.post(reverse("owner_incidents"), {
            "resource": self.sauna.pk, "description": "Сбой", "request_key": uuid4(),
        })
        incident = Incident.objects.get(resource=self.sauna)
        original = local.resource_reservations.get(resource=self.sauna)
        recovery_url = reverse("owner_recover_incident", args=[incident.pk, original.pk])
        _, choice = self.client.get(recovery_url).context["options"][0]
        self.assertEqual(self.client.post(recovery_url, {
            "choice": choice, "approved": "on", "consent_note": "Согласовано по телефону",
        }).status_code, 302)

        day = timezone.localdate() - timedelta(days=2)
        due = local_time(day, 14)
        local_valid = local.promises.get(kind=Promise.Kind.CLEANLINESS)
        local_outdated = local.promises.get(kind=Promise.Kind.ACCESS)
        demo_valid = demo.promises.get(kind=Promise.Kind.CLEANLINESS)
        other_valid = other.promises.get(kind=Promise.Kind.CLEANLINESS)
        for promise in (local_valid, local_outdated, demo_valid, other_valid):
            Promise.objects.filter(pk=promise.pk).update(due_at=due)
            Evidence.objects.create(
                promise=promise, kind=Evidence.Kind.CHECKBOX, request_key=uuid4(),
                promise_version=promise.version if promise != local_outdated else promise.version + 1,
                verification_policy=promise.verification_policy,
                created_at=due - timedelta(minutes=10), valid_until=due + timedelta(minutes=10),
            )
        Evidence.objects.create(
            promise=local_outdated, kind=Evidence.Kind.CHECKBOX, request_key=uuid4(), promise_version=local_outdated.version,
            verification_policy=local_outdated.verification_policy, created_at=due + timedelta(minutes=1),
            valid_until=due + timedelta(minutes=10),
        )
        Incident.objects.filter(pk=incident.pk).update(
            reported_at=due - timedelta(hours=2), resolved_at=due - timedelta(hours=1),
        )
        IncidentImpact.objects.create(incident=incident, reservation=original, promise=local_valid)
        IncidentRecovery.objects.filter(incident=incident).update(applied_at=due)
        for booking, resource in ((demo, self.backup), (other, other_sauna)):
            row = Incident.objects.create(resource=resource, request_key=uuid4(), description="Сбой", reported_at=due)
            IncidentImpact.objects.create(incident=row, reservation=booking.resource_reservations.get(resource=resource))

        report_url = reverse("owner_statistics")
        period = {"date_from": day.isoformat(), "date_to": day.isoformat()}
        response = self.client.get(report_url, period)
        self.assertContains(response, "Надёжность")
        reliability = response.context["reliability"]
        self.assertEqual(reliability["check_totals"], ("Всего", 2, 1, 50.0))
        self.assertEqual([total for _, total in reliability["incident_metrics"]], [1, 1, 60.0, 1, 1])
        with_demo = self.client.get(report_url, {**period, "demo": "1"}).context["reliability"]
        self.assertEqual(with_demo["check_totals"][1:3], (3, 2))
        self.assertEqual(with_demo["incident_metrics"][0][1], 2)

        csv_response = self.client.get(report_url, {**period, "format": "csv"})
        csv_data = b"".join(csv_response.streaming_content).decode("utf-8-sig")
        self.assertIn("Надёжность,Применено замен услуг,1", csv_data)
        another_day = (day - timedelta(days=1)).isoformat()
        empty = self.client.get(report_url, {"date_from": another_day, "date_to": another_day})
        self.assertIsNone(empty.context["reliability"]["check_totals"][3])
        manager = get_user_model().objects.create_user(username="report-manager")
        Membership.objects.create(organization=self.org, user=manager, role=Membership.Role.MANAGER)
        self.client.force_login(manager)
        self.assertNotContains(self.client.get(report_url, period), "Надёжность")

    def test_ranking_finds_nearest_available_window_after_booking_and_outage(self):
        now = timezone.now()
        self.backup.weekly_hours = {str(self.day.weekday()): ["17:00", "23:30"]}
        self.backup.guest_capacity = 4
        self.backup.save(update_fields=["weekly_hours", "guest_capacity"])
        unverified = Resource.objects.create(organization=self.org, kind=Resource.Kind.SAUNA, name="S3")
        too_small = Resource.objects.create(
            organization=self.org, kind=Resource.Kind.SAUNA, name="S4", guest_capacity=2,
        )
        booking = self.hold(self.a, Slot(self.backup, local_time(self.day, 17), local_time(self.day, 20)))
        outage_end = local_time(self.day, 21) + timedelta(minutes=25)
        Incident.objects.create(
            resource=self.backup, request_key=uuid4(), description="Обслуживание",
            reported_at=local_time(self.day, 19), expected_end=outage_end,
        )
        Incident.objects.create(
            resource=unverified, request_key=uuid4(), description="Временно закрыта",
            reported_at=local_time(self.day, 17), expected_end=outage_end,
        )
        alternatives = alternative_slots(
            self.slot, local_time(self.day, 14), local_time(self.out, 12), 4, now,
            failed_resource_id=self.sauna.pk,
        )
        self.assertEqual(alternatives[0], Slot(self.backup, outage_end, outage_end + timedelta(hours=2)))
        self.assertEqual(alternatives[1], Slot(unverified, outage_end, outage_end + timedelta(hours=2)))
        self.assertNotIn(too_small, [slot.resource for slot in alternatives])
        self.assertEqual(booking.resource_reservations.get(resource=self.backup).status, ResourceReservation.Status.HELD)

        result = evaluate_booking_request(
            cottage=self.b, check_in=self.day, check_out=self.out, guest_count=4,
            services=(Slot(too_small, self.slot.start_at, self.slot.end_at),),
        )
        self.assertIn("CAPACITY_TOO_LOW", dict(result.reasons))
        self.assertEqual(result.alternatives[0], self.slot)

    def test_weekly_hours_filter_preview_alternatives_and_confirmation(self):
        day = str(self.day.weekday())
        self.sauna.weekly_hours = {day: ["16:00", "19:00"]}
        self.sauna.save(update_fields=["weekly_hours"])
        self.backup.weekly_hours = {}
        self.backup.save(update_fields=["weekly_hours"])
        result = evaluate_booking_request(cottage=self.a, check_in=self.day, check_out=self.out, services=(self.slot,))
        self.assertEqual(result.status, "INFEASIBLE")
        self.assertIn("OUTSIDE_RESOURCE_HOURS", dict(result.reasons))
        self.assertEqual(
            result.alternatives,
            (
                Slot(self.sauna, local_time(self.day, 17), local_time(self.day, 19)),
                Slot(self.sauna, local_time(self.day, 16), local_time(self.day, 18)),
            ),
        )
        with self.assertRaises(BookingRejected):
            self.hold(self.a)
        self.assertFalse(Booking.objects.exists())

        self.sauna.weekly_hours = {day: ["19:00", "21:00"]}
        self.sauna.save(update_fields=["weekly_hours"])
        booking = self.hold(self.a)
        Resource.objects.filter(pk=self.sauna.pk).update(weekly_hours={})
        with self.assertRaises(BookingRejected):
            confirm_prepayment(self.owner.pk, booking.reference, 1000)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.HOLD)

    def test_owner_cannot_set_hours_that_cut_off_active_slot(self):
        self.hold(self.a)
        url = reverse("owner_resource_edit", args=[self.sauna.pk])
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(url), "Рабочие часы по Бишкеку")
        day = self.day.weekday()
        fields = {"action": "weekly-hours", "enabled": "on", f"{day}_start": "19:00", f"{day}_end": "20:00"}
        self.assertContains(self.client.post(url, fields), "пересекается с действующей бронью", status_code=409)
        self.sauna.refresh_from_db()
        self.assertIsNone(self.sauna.weekly_hours)
        self.assertRedirects(self.client.post(url, {**fields, f"{day}_end": "21:00"}), url)
        self.sauna.refresh_from_db()
        self.assertEqual(self.sauna.weekly_hours, {str(day): ["19:00", "21:00"]})

    def test_overnight_schedule_accepts_adjacent_windows_and_rejects_gaps(self):
        day, following = str(self.day.weekday()), str(self.out.weekday())
        hours = {day: ("22:00", "02:00"), following: ("02:00", "04:00")}
        start, end = local_time(self.day, 23), local_time(self.out, 4)
        self.assertTrue(within_weekly_hours(hours, start, end))
        self.assertTrue(within_weekly_hours(hours, local_time(self.out, 1), end))
        self.assertFalse(within_weekly_hours(hours, start, end + timedelta(minutes=1)))
        hours[following] = ("02:01", "04:00")
        self.assertFalse(within_weekly_hours(hours, start, end))

    def two_service_request(self):
        transport = Resource.objects.create(
            organization=self.org, name="Трансфер «Ала-Тоо»", kind=Resource.Kind.TRANSPORT,
        )
        return transport, {
            "check_in": self.day.isoformat(), "check_out": self.out.isoformat(), "request_key": uuid4(),
            "guest_name": "Гость", "guest_phone": "+996555000000", "guest_count": 4,
            "service_resource": self.sauna.pk, "service_start": self.slot.start_at.isoformat(),
            "service_end": self.slot.end_at.isoformat(), "second_service_resource": transport.pk,
            "second_service_start": local_time(self.day, 15).isoformat(),
            "second_service_end": local_time(self.day, 16).isoformat(),
        }

    def test_two_services_get_one_reserve_and_confirm_together(self):
        transport, data = self.two_service_request()
        storefront = reverse("storefront", args=[self.a.slug])
        self.assertContains(self.client.get(storefront), "Вторая услуга")
        response = self.client.post(storefront, data)
        self.assertEqual(response.status_code, 303)
        booking = Booking.objects.get(cottage=self.a)
        self.assertEqual(booking.resource_reservations.filter(status="held").count(), 3)
        self.assertSetEqual(
            set(booking.promises.values_list("kind", flat=True)),
            {Promise.Kind.ACCESS, Promise.Kind.CLEANLINESS, Promise.Kind.SAUNA, Promise.Kind.TRANSFER},
        )
        self.assertContains(self.client.get(response["Location"]), transport.name, html=False)
        self.assertContains(self.client.get(response["Location"]), self.sauna.name)
        self.assertEqual(self.client.post(storefront, data)["Location"], response["Location"])
        self.assertEqual(Booking.objects.count(), 1)
        confirm_prepayment(self.owner.pk, booking.reference, 1000)
        self.assertEqual(booking.resource_reservations.filter(status="confirmed").count(), 3)

    def test_unavailable_second_service_does_not_leave_partial_booking(self):
        transport, data = self.two_service_request()
        transport.weekly_hours = {}
        transport.save(update_fields=["weekly_hours"])
        storefront = reverse("storefront", args=[self.a.slug])
        self.assertContains(self.client.post(storefront, data), "не работает в выбранное время", status_code=409)
        self.assertFalse(Booking.objects.exists())
        self.assertFalse(ResourceReservation.objects.exists())
        self.assertFalse(Promise.objects.exists())
        self.assertFalse(ProductEvent.objects.exists())
        transport.is_active = False
        transport.save(update_fields=["is_active"])
        self.assertEqual(self.client.post(storefront, data).status_code, 400)
        self.assertFalse(Booking.objects.exists())

    def test_owner_preview_and_manual_booking_accept_both_types(self):
        transport, data = self.two_service_request()
        self.client.force_login(self.owner)
        url = reverse("owner_add_booking")
        data.update(cottage=self.a.pk, source=Booking.Source.PHONE)
        duplicate = self.client.post(url, {**data, "action": "evaluate", "second_service_resource": self.backup.pk})
        self.assertContains(duplicate, "Выберите услугу другого типа", status_code=400)
        preview = self.client.post(url, {**data, "action": "evaluate"})
        self.assertEqual(preview.context["result"].status, "AT_RISK")
        self.assertFalse(Booking.objects.exists())
        self.assertEqual(self.client.post(url, {**data, "action": "save"}).status_code, 302)
        booking = Booking.objects.get(cottage=self.a)
        self.assertTrue(booking.resource_reservations.filter(resource=transport, status="confirmed").exists())
        self.assertEqual(booking.resource_reservations.filter(status="confirmed").count(), 3)

    def test_shared_service_concurrent_public_posts_and_adjacent_intervals(self):
        barrier = Barrier(2, timeout=10)

        def submit(cottage):
            try:
                payload = {
                    "check_in": self.day.isoformat(), "check_out": self.out.isoformat(),
                    "guest_name": "Демо", "guest_phone": "+0000000000",
                    "request_key": uuid4(), "guest_count": 4, "service_resource": self.sauna.pk,
                    "service_start": self.slot.start_at.isoformat(), "service_end": self.slot.end_at.isoformat(),
                }
                barrier.wait()
                return Client().post(reverse("storefront", args=[cottage.slug]), payload).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(2) as pool:
            a = pool.submit(submit, self.a)
            b = pool.submit(submit, self.b)
            self.assertEqual(sorted([a.result(timeout=15), b.result(timeout=15)]), [303, 409])
        next_slot = Slot(self.sauna, self.slot.end_at, self.slot.end_at + timedelta(hours=1))
        self.hold(self.c, next_slot)
        overlapping = Slot(self.sauna, next_slot.start_at - timedelta(minutes=1), next_slot.end_at)
        result = evaluate_booking_request(cottage=self.c, check_in=self.day, check_out=self.out, services=(overlapping,))
        self.assertEqual(result.status, "INFEASIBLE")

    def test_expiry_releases_both_slots_and_confirmed_exclusion_holds_in_postgres(self):
        booking = self.hold(self.a)
        Booking.objects.filter(pk=booking.pk).update(hold_expires_at=timezone.now() - timedelta(seconds=1))
        booking.resource_reservations.update(hold_expires_at=timezone.now() - timedelta(seconds=1))
        call_command("expire_resource_holds", verbosity=0)
        self.assertEqual(booking.resource_reservations.filter(status="expired").count(), 2)
        with self.assertRaises(BookingRejected):
            confirm_prepayment(self.owner.pk, booking.reference, 1000)
        valid = self.hold(self.b)
        confirm_prepayment(self.owner.pk, valid.reference, 1000)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ResourceReservation.objects.create(
                resource=self.sauna, start_at=self.slot.start_at, end_at=self.slot.end_at,
                status="confirmed", source="maintenance",
            )

    def test_capacity_and_readiness_use_actual_minutes(self):
        room = cottage_resource(self.a)
        room.guest_capacity = 8
        room.save(update_fields=["guest_capacity"])
        base = dict(cottage=self.a, check_in=self.day, check_out=self.out)
        self.assertIn("CAPACITY_TOO_LOW", dict(evaluate_booking_request(**base, guest_count=10).reasons))
        feasible = evaluate_booking_request(**base, guest_count=8)
        self.assertEqual((feasible.status, feasible.slack_minutes), ("FEASIBLE", 25))
        late = evaluate_booking_request(**base, cleaning_start=local_time(self.day, 12) + timedelta(minutes=35))
        self.assertEqual((late.status, late.slack_minutes), ("AT_RISK", -10))
        self.assertIn("PREPARATION_CONFLICT", dict(late.reasons))

    def test_preview_and_simulation_are_read_only_and_scoped(self):
        self.client.force_login(self.owner)
        response = self.client.post(reverse("owner_add_booking"), {
            "action": "evaluate", "cottage": self.a.pk, "source": "phone",
            "check_in": self.day.isoformat(), "check_out": self.out.isoformat(),
            "guest_name": "Демо", "guest_phone": "+0000000000", "request_key": uuid4(),
            "service_resource": self.sauna.pk, "service_start": self.slot.start_at.isoformat(),
            "service_end": self.slot.end_at.isoformat(),
        })
        self.assertContains(response, "FEASIBLE")
        self.assertFalse(Booking.objects.exists())
        booking = self.hold(self.a)
        counts = (Booking.objects.count(), ResourceReservation.objects.count(), Promise.objects.count(),
                  TelegramNotice.objects.count())
        response = self.client.post(reverse("owner_simulation"), {"sauna": self.sauna.pk})
        self.assertContains(response, "RESOURCE_UNAVAILABLE")
        self.assertContains(response, self.backup.name)
        self.assertEqual(response.context["summary"], {"affected": 1, "covered": 1, "uncovered": 0})
        self.assertContains(response, f'{reverse("owner_incidents")}?resource={self.sauna.pk}')
        self.sauna.refresh_from_db()
        booking.refresh_from_db()
        self.assertTrue(self.sauna.is_active)
        self.assertEqual(booking.status, Booking.Status.HOLD)
        self.assertEqual(counts, (Booking.objects.count(), ResourceReservation.objects.count(),
                                  Promise.objects.count(), TelegramNotice.objects.count()))
        outsider = get_user_model().objects.create_user(username="other")
        external_org = Organization.objects.create(name="Другой владелец", slug="outside")
        Membership.objects.create(organization=external_org, user=outsider, role=Membership.Role.OWNER)
        self.client.force_login(outsider)
        self.assertEqual(self.client.get(reverse("owner_booking_promises", args=[booking.reference])).status_code, 404)
        self.assertEqual(self.client.get(reverse("owner_resource_edit", args=[self.sauna.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse("owner_simulation"), {"sauna": self.sauna.pk}).status_code, 400)

    def test_maintenance_blocks_services_and_reopening_releases_the_slot(self):
        self.client.force_login(self.owner)
        resource_page = reverse("owner_resource_edit", args=[self.sauna.pk])
        closed = self.client.post(resource_page, {
            "action": "maintenance", "start_at": self.slot.start_at.isoformat(),
            "end_at": self.slot.end_at.isoformat(),
        })
        self.assertEqual(closed.status_code, 302)
        closure = ResourceReservation.objects.get(source="maintenance")
        with self.assertRaises(BookingRejected):
            self.hold(self.a)
        self.assertEqual(self.client.post(reverse("owner_reopen_resource_slot", args=[
            self.sauna.pk, closure.pk,
        ])).status_code, 302)
        self.hold(self.a)


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class DemoJourneyTests(TestCase):
    def test_reseed_refuses_a_scenario_slug_taken_outside_the_demo(self):
        with patch.dict(environ, {"BOSOGO_DEMO_OWNER_PASSWORD": "test-fixture-owner-2026"}):
            call_command("seed_demo", stdout=StringIO())
        other = Organization.objects.create(name="Чужая", slug="someone-else")
        Cottage.objects.create(organization=other, name="Чужой", slug="bosogo-40-b", weekday_price=1, weekend_price=1)
        with self.assertRaisesMessage(CommandError, "outside the demo"):
            call_command("seed_bosogo_demo", stdout=StringIO())
        self.assertFalse(Booking.objects.filter(guest_name__in=DEMO_GUESTS).exists())

    def test_demo_outage_from_simulation_to_guest_passport(self):
        password = "test-fixture-owner-2026"
        output = StringIO()
        with patch.dict(environ, {"BOSOGO_DEMO_OWNER_PASSWORD": password}):
            call_command("seed_demo", stdout=output)
        for _ in range(2):
            call_command("seed_bosogo_demo", stdout=output)
        sauna = Resource.objects.get(name="Баня S1", organization__slug="bosogo-demo")
        scenario = Cottage.objects.filter(slug__in=["bosogo-40-a", "bosogo-40-b", "bosogo-40-c"])
        self.assertEqual(scenario.count(), 3)
        self.assertFalse(scenario.filter(is_demo=True).exists())
        backup = Resource.objects.get(name="Баня S2", organization__slug="bosogo-demo")
        booking, neighbor = list(Booking.objects.filter(guest_name__in=DEMO_GUESTS).order_by("guest_name"))
        initial_money = (booking.total_price, booking.amount_paid)
        self.assertEqual(initial_money[1], 1000)
        original = booking.resource_reservations.get(resource=sauna)
        adjacent = neighbor.resource_reservations.get(resource=sauna)
        self.assertEqual(original.end_at, adjacent.start_at)

        owner = Client(enforce_csrf_checks=True)
        login_url = reverse("owner_login")
        self.assertEqual(owner.get(login_url).status_code, 200)
        self.assertRedirects(owner.post(login_url, {
            "username": "bosogo-owner", "password": password,
            "csrfmiddlewaretoken": owner.cookies["csrftoken"].value,
        }), reverse("owner_home"))

        def owner_post(url, **fields):
            return owner.post(url, {**fields, "csrfmiddlewaretoken": owner.cookies["csrftoken"].value})

        simulation_url = reverse("owner_simulation")
        self.assertEqual(owner.get(simulation_url).status_code, 200)
        simulation = owner_post(simulation_url, sauna=sauna.pk)
        self.assertEqual([hit[0].pk for hit in simulation.context["hits"]], [booking.pk, neighbor.pk])
        self.assertContains(simulation, backup.name)
        self.assertFalse(Incident.objects.exists())
        self.assertEqual(original.status, ResourceReservation.Status.CONFIRMED)

        incidents_url = reverse("owner_incidents")
        request_key = owner.get(incidents_url).context["form"].initial["request_key"]
        report = owner_post(incidents_url, resource=sauna.pk, request_key=request_key, description="Сбой для демо")
        incident = Incident.objects.get(resource=sauna)
        self.assertRedirects(report, reverse("owner_incident", args=[incident.pk]))
        recovery_url = reverse("owner_recover_incident", args=[incident.pk, original.pk])
        proposed, token = owner.get(recovery_url).context["options"][0]
        self.assertEqual((proposed.resource, proposed.start_at), (backup, original.start_at))
        self.assertRedirects(owner_post(recovery_url, action="propose", choice=token), recovery_url)

        passport_url = urlsplit(owner.get(recovery_url).context["passport_url"]).path
        guest = Client(enforce_csrf_checks=True)
        passport = guest.get(passport_url)
        self.assertContains(passport, "Согласиться на этот слот")
        self.assertContains(passport, "Текущие условия · версия 1")
        self.assertEqual(passport["Referrer-Policy"], "strict-origin")
        offer = passport.context["offers"].get()
        consent = guest.post(passport_url, {
            "offer_id": offer.pk, "csrfmiddlewaretoken": guest.cookies["csrftoken"].value,
        }, HTTP_ORIGIN="http://testserver", HTTP_REFERER="http://testserver/")
        self.assertEqual(consent.status_code, 303)
        self.assertEqual(consent["Referrer-Policy"], "strict-origin")
        self.assertFalse(IncidentRecovery.objects.exists())
        attention = owner.get(reverse("owner_attention"), {"demo": "1"})
        self.assertContains(attention, recovery_url)
        self.assertRedirects(
            owner_post(recovery_url, action="apply_offer", offer_id=offer.pk),
            reverse("owner_incident", args=[incident.pk]),
        )

        final_passport = guest.get(passport_url)
        self.assertContains(final_passport, "Текущие условия · версия 2")
        self.assertContains(final_passport, "Предыдущие условия")
        self.assertEqual(final_passport.context["services"][0]["name"], backup.name)
        self.assertEqual(final_passport.context["history"][0][1][0]["name"], sauna.name)
        booking.refresh_from_db()
        adjacent.refresh_from_db()
        self.assertEqual((booking.total_price, booking.amount_paid), initial_money)
        self.assertEqual(adjacent.status, ResourceReservation.Status.CONFIRMED)
        reliability = owner.get(reverse("owner_statistics"), {"demo": "1"}).context["reliability"]
        self.assertEqual(dict(reliability["incident_metrics"])["Применено замен услуг"], 1)


class PromiseBackfillTests(TransactionTestCase):
    def test_existing_booking_and_block_survive_upgrade(self):
        before = [("bookings", "0014_booking_deposit_movements")]
        after = MigrationExecutor(connection).loader.graph.leaf_nodes()
        MigrationExecutor(connection).migrate([("bookings", "0007_bookingpayment")])
        self.addCleanup(self.restore_latest_migrations)
        executor = MigrationExecutor(connection)
        executor.migrate(before)
        legacy = executor.loader.project_state(before).apps
        org = legacy.get_model("bookings", "Organization").objects.create(name="Legacy", slug="legacy")
        cottage = legacy.get_model("bookings", "Cottage").objects.create(
            organization=org, name="Legacy", slug="legacy", location="Demo", weekday_price=100, weekend_price=100,
        )
        start = timezone.localdate() + timedelta(days=1)
        booking = legacy.get_model("bookings", "Booking").objects.create(
            cottage=cottage, check_in=start, check_out=start + timedelta(days=1),
            guest_name="Legacy", guest_phone="+0000000000", request_key=uuid4(), total_price=100,
            prepayment_amount=25, hold_expires_at=timezone.now(), status="confirmed",
        )
        legacy.get_model("bookings", "BookingDepositMovement").objects.create(
            booking=booking, request_key=uuid4(), kind="received", amount=30,
        )
        done_at = timezone.now()
        old_task = legacy.get_model("bookings", "CleaningTask").objects.create(
            booking=booking, done_at=done_at,
        )
        legacy.get_model("bookings", "CottageBlock").objects.create(
            cottage=cottage, reason="maintenance", check_in=start + timedelta(days=1),
            check_out=start + timedelta(days=2),
        )
        MigrationExecutor(connection).migrate(after)
        current = Booking.objects.get(pk=booking.pk)
        self.assertEqual((current.prepayment_amount, current.total_price, current.reference),
                         (25, 100, booking.reference))
        self.assertEqual(current.deposit_balance, 30)
        self.assertEqual(current.prepayment_instructions, "")
        task = CleaningTask.objects.get(pk=old_task.pk)
        self.assertIsNone(task.started_at)
        self.assertEqual(task.done_at, done_at)
        self.assertEqual(current.promises.count(), 2)
        self.assertEqual(ResourceReservation.objects.filter(
            resource__cottage_id=cottage.pk, status="confirmed",
        ).count(), 2)

    @staticmethod
    def restore_latest_migrations():
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
