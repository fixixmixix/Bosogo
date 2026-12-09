from datetime import timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import Booking, Cottage, Membership, Organization, OrganizationSubscription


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
