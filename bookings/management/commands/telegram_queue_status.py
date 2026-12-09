import json

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from bookings.models import TelegramDeliveryHeartbeat, TelegramNotice
from bookings.notifications import queue_status


class Command(BaseCommand):
    help = "Report Telegram delivery queue counts and check delivery health."

    def add_arguments(self, parser):
        parser.add_argument("--max-ready-age", type=int, default=120, help="Allowed wait before delivery, in seconds.")
        parser.add_argument("--max-worker-age", type=int, help="Fail if the delivery worker has not polled within this many seconds.")

        parser.add_argument("--fail-on-exhausted", action="store_true", help="Fail if any active delivery exhausted its attempts.")

    def handle(self, *args, **options):
        threshold = options["max_ready_age"]
        if threshold < 1:
            raise CommandError("--max-ready-age must be positive.")
        worker_threshold = options["max_worker_age"]
        if worker_threshold is not None and worker_threshold < 1:
            raise CommandError("--max-worker-age must be positive.")

        last_poll = TelegramDeliveryHeartbeat.objects.filter(pk=1).values_list("last_polled_at", flat=True).first()
        now = timezone.now()
        status = queue_status(TelegramNotice.objects.all(), now)
        age = status["oldest_ready_seconds"]
        overdue = age is not None and age >= threshold
        worker_age = max(0, int((now - last_poll).total_seconds())) if last_poll else None
        stale = None if worker_threshold is None else worker_age is None or worker_age >= worker_threshold
        self.stdout.write(json.dumps({
            **status, "overdue": overdue, "worker_stale": stale,
            "worker_last_poll_at": last_poll.isoformat() if last_poll else None,
            "worker_poll_age_seconds": worker_age,
        }))
        if stale:
            raise CommandError("The Telegram delivery worker heartbeat is missing or overdue.")
        if overdue:
            raise CommandError("An active Telegram notification is overdue for delivery.")
        if options["fail_on_exhausted"] and status["failed"]:
            raise CommandError("An active Telegram notification has exhausted its delivery attempts.")
