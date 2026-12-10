from django.core.management.base import BaseCommand, CommandError

from config.monitoring import web_error_event, web_sentry_client


class Command(BaseCommand):
    help = "Send a synthetic web monitoring event to the configured Sentry project."

    def add_arguments(self, parser):
        parser.add_argument("--status", type=int, choices=(500, 503), default=503)

    def handle(self, *args, **options):
        client = web_sentry_client()
        if client is None:
            raise CommandError("Set BOSOGO_WEB_SENTRY_DSN before testing web monitoring.")
        status = options["status"]
        event = web_error_event("health", status)
        event["message"] = f"BosoGo web monitoring test (HTTP {status})"
        event["tags"]["synthetic"] = "true"
        event["fingerprint"] = ["web-alert-test", "health", str(status)]
        event_id = client.capture_event(event)
        if event_id is None:
            raise CommandError("Sentry did not queue the test event.")
        client.flush(timeout=5)
        self.stdout.write(f"Test event {event_id}. Verify delivery and your alert rule in Sentry.")
