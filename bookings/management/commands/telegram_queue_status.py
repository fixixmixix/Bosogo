import json

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from bookings.models import TelegramNotice
from bookings.notifications import queue_status


class Command(BaseCommand):
    help = "Report delivery queue counts and fail if ready Telegram work is overdue."

    def add_arguments(self, parser):
        parser.add_argument("--max-ready-age", type=int, default=120, help="Allowed wait before delivery, in seconds.")

    def handle(self, *args, **options):
        threshold = options["max_ready_age"]
        if threshold < 1:
            raise CommandError("--max-ready-age must be positive.")
        status = queue_status(TelegramNotice.objects.all(), timezone.now())
        age = status["oldest_ready_seconds"]
        overdue = age is not None and age >= threshold
        self.stdout.write(json.dumps({**status, "overdue": overdue}))
        if overdue:
            raise CommandError("An active Telegram notification is overdue for delivery.")
