import asyncio
import os

from aiogram.utils.token import TokenValidationError
from django.core.management.base import BaseCommand, CommandError

from bookings.telegram import run_bot


class Command(BaseCommand):
    help = "Run the BosoGo Telegram bot and deliver pending notifications."

    def handle(self, *args, **options):
        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        if not token:
            raise CommandError("Set TELEGRAM_BOT_TOKEN before starting the bot.")
        try:
            asyncio.run(run_bot(token))
        except TokenValidationError as error:
            raise CommandError("TELEGRAM_BOT_TOKEN has an invalid format.") from error
