from datetime import timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from .models import Booking, Cottage, Membership, Organization, Resource, ResourceReservation
from .promises import Slot, local_time
from .services import BookingRejected, confirm_prepayment, reserve


class OwnerCancellationTests(TransactionTestCase):
    """Audit scenario 13: an owner cancels a booking and the same slots become bookable again."""

    def setUp(self):
        self.org = Organization.objects.create(name="Отмена", slug="cancel-audit")
        self.owner = get_user_model().objects.create_user(username="cancel-owner")
        Membership.objects.create(organization=self.org, user=self.owner, role=Membership.Role.OWNER)
        self.cottage = Cottage.objects.create(
            organization=self.org, name="A", slug="cancel-a", location="Демо",
            weekday_price=6500, weekend_price=8500, is_published=True,
        )
        self.sauna = Resource.objects.create(organization=self.org, name="S1", kind=Resource.Kind.SAUNA)
        self.day = timezone.localdate() + timedelta(days=3)
        self.out = self.day + timedelta(days=1)
        self.slot = Slot(self.sauna, local_time(self.day, 19), local_time(self.day, 21))

    def hold(self):
        return reserve(
            self.cottage.pk, check_in=self.day, check_out=self.out, guest_count=4,
            guest_name="Демо", guest_phone="+0000000000", request_key=uuid4(),
            services=(self.slot,),
        )

    def cancel_url(self, booking):
        return reverse("owner_booking_action", args=[booking.reference, "cancel"])

    def test_cancellation_releases_cottage_and_service_for_a_new_booking(self):
        booking = self.hold()
        confirm_prepayment(self.owner.pk, booking.reference, 1000)
        with self.assertRaises(BookingRejected):
            self.hold()

        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(self.cancel_url(booking)).status_code, 302)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.CANCELLED)
        self.assertFalse(booking.resource_reservations.exclude(
            status=ResourceReservation.Status.CANCELLED,
        ).exists())

        # A repeated click does not fail or change anything.
        self.assertEqual(self.client.post(self.cancel_url(booking)).status_code, 302)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.CANCELLED)

        rebooked = self.hold()
        self.assertEqual(rebooked.status, Booking.Status.HOLD)
        self.assertEqual(
            set(rebooked.resource_reservations.values_list("resource_id", flat=True)),
            {self.sauna.pk, self.cottage.resource.pk},
        )

    def test_owner_of_another_organization_cannot_cancel(self):
        booking = self.hold()
        confirm_prepayment(self.owner.pk, booking.reference, 1000)
        other_org = Organization.objects.create(name="Чужая", slug="cancel-other")
        intruder = get_user_model().objects.create_user(username="cancel-intruder")
        Membership.objects.create(organization=other_org, user=intruder, role=Membership.Role.OWNER)

        self.client.force_login(intruder)
        self.assertEqual(self.client.post(self.cancel_url(booking)).status_code, 404)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.CONFIRMED)
        self.assertEqual(booking.resource_reservations.filter(
            status=ResourceReservation.Status.CONFIRMED,
        ).count(), 2)
