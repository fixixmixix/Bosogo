from datetime import timedelta
from io import BytesIO, StringIO
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from .incidents import record_incident
from .models import (
    Booking, CleaningTask, Cottage, Evidence, Membership, Organization, Promise, Resource, ResourceReservation,
)
from .operations import cleaning_plans, upcoming_cleaning_tasks
from .promises import local_time
from .readiness import EVIDENCE_TTL, PHOTO_RETENTION
from .telegram import list_tasks, staff_ready


class ReadinessTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        org = Organization.objects.create(name="Readiness", slug="readiness")
        elsewhere = Organization.objects.create(name="Other", slug="other")
        users = get_user_model()
        cls.owner = users.objects.create_user(username="proof-owner")
        cls.manager = users.objects.create_user(username="proof-manager")
        cls.outsider = users.objects.create_user(username="proof-outsider")
        Membership.objects.create(organization=org, user=cls.owner, role=Membership.Role.OWNER)
        Membership.objects.create(organization=org, user=cls.manager, role=Membership.Role.MANAGER)
        Membership.objects.create(organization=elsewhere, user=cls.outsider, role=Membership.Role.OWNER)
        cls.cleaner = Membership.objects.create(
            organization=org, user=users.objects.create_user(username="proof-cleaner"),
            role=Membership.Role.CLEANER, telegram_chat_id=500,
        )
        cls.cottage = Cottage.objects.create(
            name="Домик", slug="proof-home", location="Чон-Кемин", organization=org,
            weekday_price=5000, weekend_price=5000,
        )
        cls.room = Resource.objects.create(
            name=cls.cottage.name, cottage=cls.cottage, organization=org, kind=Resource.Kind.COTTAGE,
        )
        cls.today = timezone.localdate() + timedelta(days=1)
        cls.now = local_time(cls.today, 13)
        cls.booking = Booking.objects.create(
            cottage=cls.cottage, check_in=cls.today, check_out=cls.today + timedelta(days=3),
            guest_name="Гость", guest_phone="+0000000000", status=Booking.Status.CONFIRMED,
            total_price=15000, hold_expires_at=cls.now, request_key=uuid4(),
        )
        cls.promise = Promise.objects.create(
            booking=cls.booking, kind=Promise.Kind.HEATING, title="Отопление", due_at=local_time(cls.today, 14),
        )
        cls.promise.resources.add(cls.room)

    def setUp(self):
        self.client.force_login(self.owner)
        clock = patch("django.utils.timezone.now", return_value=self.now)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.graph = reverse("owner_booking_promises", args=[self.booking.reference])
        self.check = reverse("owner_promise_check", args=[self.booking.reference, self.promise.pk])

    @staticmethod
    def photo():
        buffer = BytesIO()
        Image.new("RGB", (32, 32), "beige").save(buffer, format="JPEG")
        return buffer.getvalue()

    def submit(self, **overrides):
        return self.client.post(self.check, {
            "action": "record", "version": self.promise.version, "request_key": uuid4(), "checked": "on", **overrides,
        })

    def test_staff_ready_reuses_private_evidence_and_checks_assignment(self):
        self.cottage.cleaner = self.cleaner
        self.cottage.save(update_fields=["cleaner"])
        answer = AsyncMock()
        message = Mock(chat=Mock(id=500), message_id=201, answer=answer, photo=[])
        bot = Mock(download=AsyncMock())
        args = f"{self.promise.pk} {self.promise.version}"
        async_to_sync(staff_ready)(message, Mock(args=None), bot)
        self.assertIn(f"/ready {args}", answer.await_args.args[0])

        message.chat.id = 501
        async_to_sync(staff_ready)(message, Mock(args=args), bot)
        self.assertFalse(Evidence.objects.exists())
        bot.download.assert_not_awaited()
        message.chat.id = 500

        async_to_sync(staff_ready)(message, Mock(args=args), bot)
        async_to_sync(staff_ready)(message, Mock(args=args), bot)
        self.assertEqual(Evidence.objects.filter(promise=self.promise).count(), 1)
        basic = Evidence.objects.get(promise=self.promise)
        self.assertEqual(basic.created_by, self.cleaner.user)
        self.assertEqual(basic.kind, Evidence.Kind.CHECKBOX)

        self.assertRedirects(self.client.post(self.check, {
            "action": "policy", "version": self.promise.version, "policy": Promise.Verification.PHOTO,
        }), self.check)
        self.promise.refresh_from_db()
        message.message_id = 202
        async_to_sync(staff_ready)(message, Mock(args=args), bot)
        self.assertIn("изменилась", answer.await_args.args[0])
        locked_args = f"{self.promise.pk} {self.promise.version}"
        async_to_sync(staff_ready)(message, Mock(args=locked_args), bot)
        self.assertIn("фото JPEG", answer.await_args.args[0])

        async def download(size, *, destination, timeout):
            destination.write(self.photo())

        bot.download.side_effect = download
        message.photo = [Mock(file_size=100)]
        async_to_sync(staff_ready)(message, Mock(args=locked_args), bot)
        proof = Evidence.objects.get(promise=self.promise, kind=Evidence.Kind.PHOTO)
        self.assertEqual(proof.created_by, self.cleaner.user)
        self.assertIsNotNone(proof.photo)
        self.assertContains(self.client.get(self.check), self.cleaner.user.username)
        url = reverse("owner_evidence_photo", args=[self.booking.reference, proof.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.client.force_login(self.cleaner.user)
        self.assertEqual(self.client.get(url).status_code, 404)

        self.cleaner.telegram_chat_id = None
        self.cleaner.save(update_fields=["telegram_chat_id"])
        message.message_id = 203
        bot.download.reset_mock()
        async_to_sync(staff_ready)(message, Mock(args=locked_args), bot)
        bot.download.assert_not_awaited()
        self.assertEqual(Evidence.objects.filter(promise=self.promise).count(), 2)

    def test_photo_policy_requires_valid_photo_and_scopes_access_and_retention(self):
        result = self.client.post(self.check, {
            "action": "policy", "version": self.promise.version, "policy": Promise.Verification.PHOTO,
        })
        self.assertRedirects(result, self.check)
        self.promise.refresh_from_db()
        self.assertContains(self.submit(), "обязательно фото JPEG", status_code=409)
        bogus = SimpleUploadedFile("proof.jpg", b"fake image", content_type="image/jpeg")
        self.assertContains(self.submit(photo=bogus), "Отправьте корректное фото JPEG", status_code=400)
        self.assertFalse(Evidence.objects.exists())
        self.promise.refresh_from_db()
        self.assertEqual(self.promise.state, Promise.State.PLANNED)

        self.client.force_login(self.manager)
        self.assertEqual(self.client.post(self.check, {"action": "policy"}).status_code, 404)
        photo = SimpleUploadedFile("proof.jpg", self.photo(), content_type="image/jpeg")
        self.assertRedirects(self.submit(photo=photo), self.check)
        evidence = Evidence.objects.get(promise=self.promise)
        self.assertEqual(evidence.created_by, self.manager)
        self.assertContains(self.client.get(self.graph), "Готово")
        url = reverse("owner_evidence_photo", args=[self.booking.reference, evidence.pk])
        response = self.client.get(url)
        self.assertEqual(response["Content-Type"], "image/jpeg")
        self.assertIn("no-store", response["Cache-Control"])
        self.assertTrue(response.content.startswith(b"\xff\xd8"))

        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.submit().status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)
        self.clock.return_value = self.now + PHOTO_RETENTION
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(url).status_code, 404)
        call_command("purge_evidence_photos", stdout=StringIO())
        evidence.refresh_from_db()
        self.assertIsNone(evidence.photo)
        self.assertEqual(evidence.kind, Evidence.Kind.PHOTO)

    def test_incident_and_expiration_require_fresh_check_without_duplicates(self):
        key = uuid4()
        for _ in range(2):
            self.assertRedirects(self.submit(request_key=key), self.check)
        self.assertEqual(self.promise.evidence.count(), 1)
        self.assertContains(self.client.get(self.graph), "Готово")

        departure = Booking.objects.create(
            cottage=self.cottage, check_in=self.today - timedelta(days=1), check_out=self.today,
            guest_name="Гость", guest_phone="+0000000000", status=Booking.Status.COMPLETED,
            total_price=5000, hold_expires_at=self.now, request_key=uuid4(),
        )
        task = CleaningTask.objects.create(booking=departure, cleaner=self.cleaner)
        self.clock.return_value = self.now + timedelta(minutes=10)
        record_incident(task.pk, self.cleaner.telegram_chat_id, 1, "Сбой отопления", self.photo())
        graph = self.client.get(self.graph)
        self.assertContains(graph, "После проверки есть сообщение о поломке.")
        self.assertNotContains(graph, "Готово")

        self.clock.return_value = self.now + timedelta(minutes=20)
        self.assertRedirects(self.submit(), self.check)
        self.assertContains(self.client.get(self.graph), "Готово")
        self.clock.return_value += EVIDENCE_TTL
        graph = self.client.get(self.graph)
        self.assertContains(graph, "Срок подтверждения истёк")
        self.assertNotContains(graph, "Готово")
        self.assertEqual(self.promise.evidence.count(), 2)

    def test_cleanliness_uses_previous_cleaning_and_blocks_verification_until_finished(self):
        self.promise.kind = Promise.Kind.CLEANLINESS
        self.promise.title = "Чистота"
        self.promise.save(update_fields=["kind", "title"])
        self.assertContains(self.client.get(self.graph), "Недостаточно данных")
        departure = Booking.objects.create(
            cottage=self.cottage, check_in=self.today - timedelta(days=1), check_out=self.today,
            guest_name="Гость", guest_phone="+0000000000", status=Booking.Status.COMPLETED,
            total_price=5000, hold_expires_at=self.now, request_key=uuid4(),
        )
        task = CleaningTask.objects.create(booking=departure, started_at=local_time(self.today, 12))
        self.assertContains(self.client.get(self.graph), "Запас 25 мин.")
        self.assertContains(self.submit(), "завершите уборку", status_code=409)
        task.done_at = self.now
        task.save(update_fields=["done_at"])
        self.assertNotContains(self.client.get(self.graph), "Готово")
        self.assertRedirects(self.submit(), self.check)
        self.assertEqual(Evidence.objects.get().task_id, task.pk)
        self.assertContains(self.client.get(self.graph), "Готово")

    def test_policy_change_preserves_history_and_rejects_outdated_form(self):
        self.assertRedirects(self.submit(), self.check)
        self.assertRedirects(self.client.post(self.check, {
            "action": "policy", "version": self.promise.version, "policy": Promise.Verification.PHOTO,
        }), self.check)
        graph = self.client.get(self.graph)
        self.assertNotContains(graph, "Готово")
        self.assertContains(graph, "Условия проверки изменились")
        self.assertContains(self.submit(), "Условия изменились", status_code=409)
        self.assertEqual(Evidence.objects.get().promise_version, self.promise.version)

    def test_cleaner_shift_and_time_off_change_queue_and_readiness(self):
        staff = Resource.objects.create(
            name="Смена", kind=Resource.Kind.STAFF, organization=self.cottage.organization,
            staff_member=self.cleaner, weekly_hours={str(self.today.weekday()): ["13:00", "17:00"]},
        )
        departure = Booking.objects.create(
            cottage=self.cottage, check_in=self.today - timedelta(days=1), check_out=self.today,
            guest_name="Гость", guest_phone="+0000000000", status=Booking.Status.COMPLETED,
            total_price=5000, hold_expires_at=self.now, request_key=uuid4(),
        )
        task = CleaningTask.objects.create(booking=departure, cleaner=self.cleaner)
        ResourceReservation.objects.create(
            resource=staff, start_at=self.now, end_at=local_time(self.today, 14),
            source=ResourceReservation.Source.MAINTENANCE, status=ResourceReservation.Status.CONFIRMED,
        )
        graph = self.client.get(self.graph)
        self.assertEqual(graph.context["preparation"].predicted_at, local_time(self.today, 15) + timedelta(minutes=35))
        self.assertContains(graph, "Запас -95 мин")
        queue = self.client.get(reverse("owner_tasks"))
        self.assertEqual(queue.context["rows"][0][1].shift_start, local_time(self.today, 14))
        message = Mock(chat=Mock(id=self.cleaner.telegram_chat_id), answer=AsyncMock())
        async_to_sync(list_tasks)(message, Mock(args=None))
        self.assertIn(f"Начало по графику: {self.today:%d.%m} 14:00", message.answer.await_args.args[0])
        self.assertIsNone(CleaningTask.objects.get(pk=task.pk).started_at)

        staff.weekly_hours = {}
        staff.save(update_fields=["weekly_hours"])
        self.assertContains(self.client.get(self.graph), "нет подходящего рабочего окна")
        task.started_at = self.now
        task.save(update_fields=["started_at"])
        self.assertEqual(self.client.get(self.graph).context["preparation"].predicted_at,
                         local_time(self.today, 14) + timedelta(minutes=35))

    def test_owner_can_bind_only_own_active_cleaner_to_staff_resource(self):
        staff = Resource.objects.create(name="Смена", kind=Resource.Kind.STAFF, organization=self.cottage.organization)
        url = reverse("owner_resource_edit", args=[staff.pk])
        foreign_organization = Organization.objects.get(slug="other")
        other_cleaner = Membership.objects.create(
            organization=foreign_organization, role=Membership.Role.CLEANER,
            user=get_user_model().objects.create_user(username="foreign-cleaner"),
        )
        fields = {"name": "Смена", "is_active": "on"}
        self.assertEqual(self.client.post(url, {**fields, "staff_member": other_cleaner.pk}).status_code, 400)
        staff.refresh_from_db()
        self.assertIsNone(staff.staff_member_id)
        self.assertRedirects(self.client.post(url, {**fields, "staff_member": self.cleaner.pk}), reverse("owner_resources"))
        staff.refresh_from_db()
        self.assertEqual(staff.staff_member, self.cleaner)

    def turnover(self, cottage, cleaner):
        departure = Booking.objects.create(
            cottage=cottage, check_in=self.today - timedelta(days=1), check_out=self.today,
            guest_name="Гость", guest_phone="+0000000000", status=Booking.Status.COMPLETED,
            total_price=5000, hold_expires_at=self.now, request_key=uuid4(),
        )
        return CleaningTask.objects.create(booking=departure, cleaner=cleaner)

    def additional_turnover(self, slug, cleaner, *, inspection):
        cottage = Cottage.objects.create(
            name=slug, slug=slug, location="Демо", organization=self.cottage.organization,
            weekday_price=5000, weekend_price=5000,
        )
        Resource.objects.create(
            name=slug, cottage=cottage, organization=cottage.organization, kind=Resource.Kind.COTTAGE,
            cleaning_minutes=60, inspection_minutes=inspection,
        )
        Booking.objects.create(
            cottage=cottage, check_in=self.today, check_out=self.today + timedelta(days=1),
            guest_name="Гость", guest_phone="+0000000000", status=Booking.Status.CONFIRMED,
            total_price=5000, hold_expires_at=self.now, request_key=uuid4(),
        )
        return self.turnover(cottage, cleaner)

    def test_cleaner_load_respects_deadlines_and_allows_independent_tasks_in_parallel(self):
        main_task = self.turnover(self.cottage, self.cleaner)
        earlier_deadline = self.additional_turnover("priority", self.cleaner, inspection=45)
        second_cleaner = Membership.objects.create(
            organization=self.cottage.organization, role=Membership.Role.CLEANER,
            user=get_user_model().objects.create_user(username="second-cleaner"),
        )
        independent = self.additional_turnover("parallel", second_cleaner, inspection=45)

        queue = self.client.get(reverse("owner_tasks"))
        starts = {task.pk: plan.shift_start for task, plan in queue.context["rows"]}
        self.assertEqual(starts[earlier_deadline.pk], self.now)
        self.assertEqual(starts[independent.pk], self.now)
        self.assertEqual(starts[main_task.pk], local_time(self.today, 14))
        forecast = self.client.get(self.graph).context["preparation"]
        self.assertEqual(forecast.predicted_at, local_time(self.today, 15) + timedelta(minutes=35))
        only_main = list(upcoming_cleaning_tasks(CleaningTask.objects.filter(pk=main_task.pk), self.now))
        self.assertEqual(cleaning_plans(only_main, self.now)[main_task.pk].shift_start, starts[main_task.pk])
        self.assertFalse(CleaningTask.objects.filter(started_at__isnull=False).exists())

    def test_overrunning_task_pauses_forecast_for_same_cleaner_until_completion(self):
        main_task = self.turnover(self.cottage, self.cleaner)
        started = self.additional_turnover("started", self.cleaner, inspection=45)
        started.started_at = self.now
        started.save(update_fields=["started_at"])
        plans = dict((task.pk, plan) for task, plan in self.client.get(reverse("owner_tasks")).context["rows"])
        self.assertEqual(plans[main_task.pk].shift_start, self.now + timedelta(hours=1))

        self.clock.return_value = self.now + timedelta(hours=1, minutes=1)
        graph = self.client.get(self.graph)
        self.assertIsNone(graph.context["preparation"].predicted_at)
        self.assertContains(graph, "ещё не завершил уборку")
        started.done_at = self.clock.return_value
        started.save(update_fields=["done_at"])
        forecast = self.client.get(self.graph).context["preparation"]
        self.assertEqual(forecast.predicted_at, started.done_at + timedelta(minutes=95))
