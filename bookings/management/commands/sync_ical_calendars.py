from time import sleep

from django.core.management.base import BaseCommand

from bookings.calendar_sync import claim_calendar, sync_calendar


class Command(BaseCommand):
    help = "Synchronize due iCalendar sources, once or as a background worker."

    def add_arguments(self, parser):
        parser.add_argument("--watch", action="store_true", help="Keep checking for due sources every 30 seconds.")

    def handle(self, *args, **options):
        while True:
            count = 0
            while count < 30:
                source = claim_calendar()
                if source is None:
                    break
                sync_calendar(source)
                count += 1
            if count or not options["watch"]:
                self.stdout.write(f"Calendar sources processed: {count}")
            if not options["watch"]:
                return
            sleep(30)
