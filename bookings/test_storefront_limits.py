from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from ipaddress import ip_address, ip_network
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command
from django.db import connections
from django.test import Client, SimpleTestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import Booking, Cottage, Organization, StorefrontAttempt
from .storefront_limits import client_address


class StorefrontProxyTests(SimpleTestCase):
    @override_settings(BOSOGO_TRUSTED_PROXY_NETWORKS=(ip_network("192.0.2.0/28"),))
    def test_forwarding_only_uses_configured_hops(self):
        self.assertEqual(client_address({
            "REMOTE_ADDR": "203.0.113.10", "HTTP_X_FORWARDED_FOR": "203.0.113.11",
        }), ip_address("203.0.113.10"))
        self.assertEqual(client_address({
            "REMOTE_ADDR": "::ffff:192.0.2.3",
            "HTTP_X_FORWARDED_FOR": "203.0.113.99, 203.0.113.10, 192.0.2.2",
        }), ip_address("203.0.113.10"))
        self.assertEqual(client_address({
            "REMOTE_ADDR": "192.0.2.1", "HTTP_X_FORWARDED_FOR": "203.0.113.10, invalid",
        }), ip_address("192.0.2.1"))


@override_settings(BOSOGO_STOREFRONT_POSTS_PER_MINUTE=3)
class StorefrontLimitTests(TransactionTestCase):
    def setUp(self):
        org = Organization.objects.create(name="Demo", slug="limits")
        self.urls = []
        for slug in ("limit-a", "limit-b"):
            Cottage.objects.create(
                organization=org, name=slug, slug=slug, location="Демо",
                weekday_price=5000, weekend_price=5000, is_published=True,
            )
            self.urls.append(reverse("storefront", args=[slug]))
        now = timezone.now().replace(second=10, microsecond=0)
        clock = patch("bookings.storefront_limits.timezone.now", return_value=now)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.now = now

    def test_invalid_posts_share_quota_across_cottages_and_expire(self):
        first, second = self.urls
        for path in (first, second, second):
            self.assertEqual(self.client.post(path, {}).status_code, 400)
        response = self.client.post(first, {}, HTTP_X_FORWARDED_FOR="203.0.113.99")
        self.assertContains(response, "Слишком много попыток", status_code=429)
        self.assertEqual(response["Retry-After"], "50")
        self.assertEqual(self.client.get(first).status_code, 200)
        self.assertEqual(self.client.post(first, {}, REMOTE_ADDR="203.0.113.5").status_code, 400)
        self.assertEqual(StorefrontAttempt.objects.count(), 2)
        self.assertFalse(Booking.objects.exists())
        self.clock.return_value = self.now + timedelta(seconds=50)
        self.assertEqual(self.client.post(first, {}).status_code, 400)
        self.clock.return_value += timedelta(hours=24)
        call_command("purge_storefront_attempts", stdout=StringIO())
        self.assertEqual(StorefrontAttempt.objects.count(), 1)

    def test_ipv6_clients_in_same_prefix_share_quota(self):
        for i in range(1, 5):
            response = self.client.post(self.urls[0], {}, REMOTE_ADDR=f"2001:db8:1:2::{i}")
            self.assertEqual(response.status_code, 400 if i <= 3 else 429)
        self.assertEqual(self.client.post(self.urls[0], {}, REMOTE_ADDR="2001:db8:1:3::1").status_code, 400)

    def test_booking_conflicts_count_toward_limit(self):
        first = self.urls[0]
        check_in = timezone.localdate() + timedelta(days=1)
        data = {
            "check_in": check_in.isoformat(), "check_out": (check_in + timedelta(days=1)).isoformat(),
            "guest_name": "Гость", "guest_phone": "+996555000000",
        }
        self.assertEqual(self.client.post(first, {**data, "request_key": uuid4()}).status_code, 303)
        for _ in range(2):
            self.assertEqual(self.client.post(first, {**data, "request_key": uuid4()}).status_code, 409)
        response = self.client.post(first, {**data, "request_key": uuid4()})
        self.assertEqual(response.status_code, 429)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(Booking.objects.count(), 1)

    def test_parallel_requests_cannot_exceed_limit(self):
        barrier = Barrier(6, timeout=10)

        def submit():
            try:
                barrier.wait()
                return Client().post(self.urls[0], {}, REMOTE_ADDR="203.0.113.55").status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=6) as executor:
            statuses = list(executor.map(lambda _: submit(), range(6)))
        self.assertCountEqual(statuses, [400, 400, 400, 429, 429, 429])
        self.assertEqual(StorefrontAttempt.objects.get().attempts, 3)
