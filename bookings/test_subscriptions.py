from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connections
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from .models import Booking, Cottage, Membership, Organization, OrganizationSubscription, SubscriptionPayment
from .subscription_payments import confirm_payment


class SubscriptionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.organization = Organization.objects.create(name="Наши домики", slug="subscriptions")
        cls.other = Organization.objects.create(name="Другая команда", slug="other-subscriptions")
        cls.cottage = Cottage.objects.create(
            organization=cls.organization, name="Домик", slug="subscription-cottage",
            location="Чон-Кемин", weekday_price=5000, weekend_price=5500, is_published=True,
        )
        users = get_user_model()
        cls.owner = users.objects.create_user(username="plan-owner")
        cls.manager = users.objects.create_user(username="plan-manager")
        Membership.objects.create(organization=cls.organization, user=cls.owner, role=Membership.Role.OWNER)
        Membership.objects.create(organization=cls.organization, user=cls.manager, role=Membership.Role.MANAGER)

    def setUp(self):
        self.today = timezone.localdate()
        self.storefront = reverse("storefront", args=[self.cottage.slug])

    def test_trial_paid_and_grace_boundaries(self):
        subscription = OrganizationSubscription(trial_ends_on=self.today, grace_days=2, pause_public_on_expiry=True)
        status = OrganizationSubscription.Status
        self.assertEqual(subscription.status_on(self.today), status.TRIAL)
        self.assertEqual(subscription.status_on(self.today + timedelta(days=2)), status.GRACE)
        self.assertTrue(subscription.public_reservations_paused(self.today + timedelta(days=3)))
        subscription.paid_through = self.today + timedelta(days=10)
        self.assertEqual(subscription.status_on(subscription.paid_through), status.ACTIVE)
        self.assertEqual(subscription.status_on(subscription.paid_through + timedelta(days=1)), status.GRACE)
        self.assertEqual(subscription.status_on(subscription.paid_through + timedelta(days=3)), status.EXPIRED)

    def test_owner_sees_only_their_subscription_and_keeps_export_and_calendar(self):
        OrganizationSubscription.objects.create(
            organization=self.organization, plan_name="Тариф команды", trial_ends_on=self.today - timedelta(days=1),
            pause_public_on_expiry=True,
        )
        OrganizationSubscription.objects.create(
            organization=self.other, plan_name="Чужой тариф", trial_ends_on=self.today,
        )
        url = reverse("owner_subscriptions")
        self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_login(self.owner)
        response = self.client.get(url)
        self.assertContains(response, "Тариф команды")
        self.assertContains(response, "Приём новых заявок с витрины приостановлен")
        self.assertNotContains(response, "Чужой тариф")
        self.assertEqual(self.client.get(reverse("owner_calendar")).status_code, 200)
        self.assertEqual(self.client.get(reverse("owner_download_export", args=[self.organization.pk, "bookings"])).status_code, 200)

    def test_expiry_only_pauses_new_public_requests_after_explicit_enablement(self):
        subscription = OrganizationSubscription.objects.create(
            organization=self.organization, plan_name="Пилот", trial_ends_on=self.today - timedelta(days=1),
        )
        data = {
            "guest_name": "Гость", "guest_phone": "+996555000000", "request_key": uuid4(),
            "check_in": (self.today + timedelta(days=1)).isoformat(),
            "check_out": (self.today + timedelta(days=2)).isoformat(),
        }
        self.assertContains(self.client.get(self.storefront), "Зарезервировать даты")
        first = self.client.post(self.storefront, data)
        self.assertEqual(first.status_code, 303)
        booking = Booking.objects.get()

        subscription.pause_public_on_expiry = True
        subscription.save(update_fields=["pause_public_on_expiry"])
        page = self.client.get(self.storefront)
        self.assertContains(page, "Сейчас объект не принимает новые заявки через витрину.")
        self.assertNotContains(page, "Зарезервировать даты")
        second = self.client.post(self.storefront, {**data, "request_key": uuid4()})
        self.assertEqual(second.status_code, 409)
        self.assertEqual(Booking.objects.count(), 1)
        self.assertEqual(self.client.post(self.storefront, data)["Location"], first["Location"])
        self.assertEqual(self.client.get(first["Location"]).status_code, 200)

        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(reverse("owner_booking", args=[booking.reference]), {"amount": 1000}).status_code, 302)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.CONFIRMED)


class SubscriptionPaymentTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.organization = Organization.objects.create(name="Организация оплат", slug="subscription-payments")
        cls.other = Organization.objects.create(name="Другой владелец", slug="other-payments")
        cls.today = timezone.localdate()
        cls.subscription = OrganizationSubscription.objects.create(
            organization=cls.organization, plan_name="Пилот", trial_ends_on=cls.today + timedelta(days=5),
            pause_public_on_expiry=True,
        )
        cls.admin = get_user_model().objects.create_superuser(username="billing-admin")
        cls.staff = get_user_model().objects.create_user(username="subscription-editor", is_staff=True)
        cls.staff.user_permissions.add(Permission.objects.get(codename="change_organizationsubscription"))
        cls.owner = get_user_model().objects.create_user(username="billed-owner")
        Membership.objects.create(organization=cls.organization, user=cls.owner, role=Membership.Role.OWNER)
        cls.outsider = get_user_model().objects.create_user(username="billing-outsider")
        Membership.objects.create(organization=cls.other, user=cls.outsider, role=Membership.Role.OWNER)

    def test_admin_confirmation_is_idempotent_and_future_payment_preserves_trial(self):
        url = reverse("admin:bookings_subscription_confirm_payment", args=[self.subscription.pk])
        date_start = self.subscription.trial_ends_on + timedelta(days=1)
        date_end = date_start + timedelta(days=29)
        data = {"reference": "bank-123", "amount": 1500, "period_start": date_start, "period_end": date_end}
        self.client.force_login(self.staff)
        self.assertEqual(self.client.post(url, data).status_code, 403)
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(url), "Подтвердить полученную оплату")
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertContains(self.client.post(url, {**data, "amount": 2000}), "с другой суммой или периодом")
        self.assertContains(self.client.post(url, {**data, "reference": "bank-124"}), "пересекается")
        self.assertContains(self.client.post(url, {
            **data, "reference": "bank-125", "period_start": date_end + timedelta(days=2),
            "period_end": date_end + timedelta(days=31),
        }), "есть разрыв")
        payment = SubscriptionPayment.objects.get()
        self.assertEqual(payment.confirmed_by, self.admin)
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.paid_through, date_end)
        self.assertEqual(self.subscription.status_on(date_start - timedelta(days=1)), OrganizationSubscription.Status.TRIAL)
        self.assertEqual(self.subscription.status_on(date_start), OrganizationSubscription.Status.ACTIVE)
        self.assertEqual(self.subscription.status_on(date_end + timedelta(days=1)), OrganizationSubscription.Status.EXPIRED)

        history = reverse("owner_subscription_payments", args=[self.organization.pk])
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(history).status_code, 404)
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(history), date_start.strftime("%d.%m.%Y"))
        self.assertNotContains(self.client.get(history), payment.reference)

        self.client.force_login(self.admin)
        renewal_end = date_end + timedelta(days=30)
        self.assertEqual(self.client.post(url, {
            **data, "reference": "bank-126", "period_start": date_end + timedelta(days=1),
            "period_end": renewal_end,
        }).status_code, 302)
        self.subscription.refresh_from_db()
        self.assertEqual((self.subscription.paid_from, self.subscription.paid_through), (date_start, renewal_end))
        self.assertEqual(self.subscription.payments.count(), 2)


class SubscriptionConcurrentPaymentTests(TransactionTestCase):
    def test_two_confirmations_advance_end_only_once(self):
        today = timezone.localdate()
        organization = Organization.objects.create(name="Конкурентная оплата", slug="concurrent-payments")
        sub = OrganizationSubscription.objects.create(organization=organization, plan_name="Пилот", trial_ends_on=today)
        actor = get_user_model().objects.create_user(username="confirmation-actor")
        end = today + timedelta(days=29)
        barrier = Barrier(2, timeout=10)

        def submit(_):
            try:
                barrier.wait()
                record, created = confirm_payment(
                    sub.pk, reference="external-123", amount=1500, period_start=today, period_end=end, actor_id=actor.pk,
                )
                return record.pk, created
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(submit, range(2)))
        self.assertCountEqual([created for _, created in results], [True, False])
        self.assertEqual(results[0][0], results[1][0])
        sub.refresh_from_db()
        self.assertEqual(sub.paid_through, end)
        self.assertEqual(sub.payments.count(), 1)
