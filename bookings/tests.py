from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

from django.db import connections
from django.test import Client, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from .models import Booking, Cottage, Organization


class StorefrontBookingTests(TransactionTestCase):
    def setUp(self):
        organization = Organization.objects.create(name="Demo", slug="demo")
        self.cottage = Cottage.objects.create(
            organization=organization,
            name="Домик",
            slug="cottage",
            location="Чон-Кемин",
            description="",
            weekday_price=6500,
            weekend_price=8500,
            is_published=True,
        )
        self.url = reverse("storefront", args=[self.cottage.slug])
        tomorrow = timezone.localdate() + timedelta(days=1)
        friday = tomorrow + timedelta(days=(4 - tomorrow.weekday()) % 7)
        self.check_in = friday
        self.check_out = friday + timedelta(days=2)

    def request_data(self):
        return {
            "check_in": self.check_in.isoformat(),
            "check_out": self.check_out.isoformat(),
            "guest_name": "Демо гость",
            "guest_phone": "+000 000 00 00",
            "request_key": str(uuid4()),
        }

    def test_simultaneous_applications_save_only_one_hold(self):
        barrier = Barrier(2, timeout=10)

        def submit(data):
            try:
                barrier.wait()
                return Client().post(self.url, data).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(submit, self.request_data())
            second = executor.submit(submit, self.request_data())
            statuses = sorted([first.result(timeout=15), second.result(timeout=15)])

        self.assertEqual(statuses, [303, 409])
        self.assertEqual(Booking.objects.filter(status=Booking.Status.HOLD).count(), 1)

    def test_retry_keeps_price_and_reference(self):
        data = self.request_data()
        created = self.client.post(self.url, data)
        replayed = self.client.post(self.url, data)
        self.assertEqual(created.status_code, 303)
        self.assertEqual(replayed["Location"], created["Location"])
        booking = Booking.objects.get()
        self.assertEqual(booking.total_price, 17000)
        receipt = self.client.get(created["Location"])
        self.assertContains(receipt, "Даты зарезервированы")
        self.assertContains(receipt, "data-hold-ms=")
        self.assertNotContains(receipt, booking.guest_phone)
        self.assertIn("no-store", receipt["Cache-Control"])

    def test_prepayment_instructions_are_snapshotted_for_active_reservations(self):
        instructions = "Предоплата 1500 сом.\nКонтакт: <b>демо</b>"
        Cottage.objects.filter(pk=self.cottage.pk).update(prepayment_instructions=instructions)
        self.assertNotContains(self.client.get(self.url), "Предоплата 1500 сом")
        data = self.request_data()
        created = self.client.post(self.url, data)
        self.assertEqual(created.status_code, 303)
        receipt = self.client.get(created["Location"])
        self.assertContains(receipt, "Предоплата 1500 сом")
        self.assertContains(receipt, "&lt;b&gt;демо&lt;/b&gt;")
        self.assertEqual(receipt["Referrer-Policy"], "strict-origin")

        Cottage.objects.filter(pk=self.cottage.pk).update(prepayment_instructions="Новая инструкция")
        self.assertEqual(self.client.post(self.url, data)["Location"], created["Location"])
        self.assertContains(self.client.get(created["Location"]), "Предоплата 1500 сом")
        self.assertNotContains(self.client.get(created["Location"]), "Новая инструкция")
        booking = Booking.objects.get()
        self.assertEqual(booking.prepayment_instructions, instructions)
        Booking.objects.filter(pk=booking.pk).update(status=Booking.Status.CONFIRMED)
        self.assertNotContains(self.client.get(created["Location"]), "Предоплата 1500 сом")
        Booking.objects.filter(pk=booking.pk).update(
            status=Booking.Status.HOLD, hold_expires_at=timezone.now() - timedelta(seconds=1),
        )
        self.assertNotContains(self.client.get(created["Location"]), "Предоплата 1500 сом")

    def test_requested_prepayment_is_fixed_for_the_reserve_and_capped_at_the_total(self):
        Cottage.objects.filter(pk=self.cottage.pk).update(requested_prepayment_amount=1500)
        data = self.request_data()
        first = self.client.post(self.url, data)
        self.assertEqual(first.status_code, 303)
        booking = Booking.objects.get()
        self.assertEqual(booking.requested_prepayment_amount, 1500)
        self.assertIsNone(booking.prepayment_amount)
        self.assertContains(self.client.get(first["Location"]), "1\xa0500 сом")

        Cottage.objects.filter(pk=self.cottage.pk).update(requested_prepayment_amount=100_000)
        self.assertEqual(self.client.post(self.url, data)["Location"], first["Location"])
        self.assertContains(self.client.get(first["Location"]), "1\xa0500 сом")

        later = self.request_data()
        later.update(check_in=self.check_out, check_out=self.check_out + timedelta(days=1))
        second = self.client.post(self.url, later, follow=True)
        second_booking = Booking.objects.exclude(pk=booking.pk).get()
        self.assertEqual(second_booking.requested_prepayment_amount, second_booking.total_price)
        self.assertContains(second, f"Сумма предоплаты: <strong>{second_booking.total_price:,} сом</strong>".replace(",", "\xa0"), html=False)
        Booking.objects.filter(pk=booking.pk).update(hold_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertNotContains(self.client.get(first["Location"]), "Сумма предоплаты")

    def test_demo_and_unconfigured_reservations_offer_safe_next_steps(self):
        receipt = self.client.post(self.url, self.request_data(), follow=True)
        self.assertContains(receipt, "Дождитесь сообщения владельца")
        Cottage.objects.filter(pk=self.cottage.pk).update(
            is_demo=True, prepayment_instructions="Реальные реквизиты", requested_prepayment_amount=1500,
        )
        data = self.request_data()
        data.update(check_in=self.check_out, check_out=self.check_out + timedelta(days=1))
        demo_receipt = self.client.post(self.url, data, follow=True)
        self.assertContains(demo_receipt, "Это тестовая заявка")
        self.assertNotContains(demo_receipt, "Реальные реквизиты")
        self.assertNotContains(demo_receipt, "Сумма предоплаты")

    def test_expired_hold_releases_dates(self):
        created = self.client.post(self.url, self.request_data())
        Booking.objects.update(hold_expires_at=timezone.now() - timedelta(seconds=1))
        receipt = self.client.get(created["Location"])
        self.assertContains(receipt, "Резерв истёк")
        self.assertNotContains(receipt, "data-hold-ms=")
        self.assertEqual(self.client.post(self.url, self.request_data()).status_code, 303)

    def test_departure_day_can_start_the_next_booking(self):
        self.assertEqual(self.client.post(self.url, self.request_data()).status_code, 303)
        next_stay = self.request_data()
        next_stay.update(
            check_in=self.check_out.isoformat(),
            check_out=(self.check_out + timedelta(days=1)).isoformat(),
        )
        self.assertEqual(self.client.post(self.url, next_stay).status_code, 303)

    def test_unpublished_cottage_is_not_bookable(self):
        self.cottage.is_published = False
        self.cottage.save(update_fields=["is_published"])
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.post(self.url, self.request_data()).status_code, 404)
