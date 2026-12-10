"""Load checks: many guests submit the storefront form for the same dates at once.

Each request comes from its own IP and phone, so the per-IP and per-phone limits
do not reject them; only PostgreSQL constraints decide who gets the dates.
"""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

from django.db import connections
from django.test import Client, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from .models import Booking, Cottage, Organization, Resource, ResourceReservation
from .promises import local_time

REQUESTS = 100
WORKERS = 25


class StorefrontLoadTests(TransactionTestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Load", slug="load")
        self.cottages = [
            Cottage.objects.create(
                organization=self.org, name=f"Домик {index}", slug=f"cottage-{index}",
                weekday_price=6500, weekend_price=8500, is_published=True,
            )
            for index in range(5)
        ]
        self.sauna = Resource.objects.create(organization=self.org, name="S1", kind=Resource.Kind.SAUNA)
        self.day = timezone.localdate() + timedelta(days=3)
        self.out = self.day + timedelta(days=1)

    def submit_all(self, payloads):
        barrier = Barrier(WORKERS, timeout=30)

        def submit(index, url, data):
            try:
                if index < WORKERS:
                    barrier.wait()
                address = f"10.{index // 250}.{index % 250}.1"
                return Client(REMOTE_ADDR=address).post(url, data).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=WORKERS) as executor:
            futures = [executor.submit(submit, index, *payload) for index, payload in enumerate(payloads)]
            return Counter(future.result(timeout=120) for future in futures)

    def guest(self, index, **extra):
        return {
            "check_in": self.day.isoformat(), "check_out": self.out.isoformat(),
            "guest_name": f"Гость {index}", "guest_phone": f"+996700{index:06d}",
            "request_key": str(uuid4()), **extra,
        }

    def test_hundred_guests_for_the_same_dates_get_exactly_one_hold(self):
        url = reverse("storefront", args=[self.cottages[0].slug])
        statuses = self.submit_all([(url, self.guest(index)) for index in range(REQUESTS)])

        self.assertEqual(statuses, Counter({303: 1, 409: REQUESTS - 1}))
        self.assertEqual(Booking.objects.filter(status=Booking.Status.HOLD).count(), 1)
        self.assertEqual(
            ResourceReservation.objects.filter(
                resource=self.cottages[0].resource, status=ResourceReservation.Status.HELD,
            ).count(),
            1,
        )

    def test_hundred_guests_across_cottages_never_share_one_sauna_slot(self):
        start = timezone.localtime(local_time(self.day, 19)).strftime("%Y-%m-%dT%H:%M")
        end = timezone.localtime(local_time(self.day, 21)).strftime("%Y-%m-%dT%H:%M")
        payloads = [
            (
                reverse("storefront", args=[self.cottages[index % len(self.cottages)].slug]),
                self.guest(index, guest_count=2, service_resource=self.sauna.pk, service_start=start, service_end=end),
            )
            for index in range(REQUESTS)
        ]
        statuses = self.submit_all(payloads)

        self.assertEqual(statuses, Counter({303: 1, 409: REQUESTS - 1}))
        self.assertEqual(
            ResourceReservation.objects.filter(resource=self.sauna, status=ResourceReservation.Status.HELD).count(), 1,
        )
        self.assertEqual(Booking.objects.filter(status=Booking.Status.HOLD).count(), 1)
