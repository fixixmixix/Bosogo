from django.core.management.base import BaseCommand, CommandError

from config.monitoring import web_sentry_client


class Command(BaseCommand):
    help = "Send a synthetic web monitoring event to the configured Sentry project."

    def handle(self, *args, **options):
        client = web_sentry_client()
        if client is None:
            raise CommandError("Set BOSOGO_WEB_SENTRY_DSN before testing web monitoring.")
        event_id = client.capture_event({
            "level": "error",
            "message": "BosoGo web monitoring test",
            "tags": {"service": "web", "synthetic": "true"},
        })
        client.flush(timeout=5)
        if event_id is None:
            raise CommandError("Sentry did not queue the test event.")
        self.stdout.write(f"Test event {event_id}. Verify delivery and your alert rule in Sentry.")
