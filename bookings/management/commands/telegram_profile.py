import asyncio
import os

from aiogram import Bot
from aiogram.utils.token import TokenValidationError
from django.core.management.base import BaseCommand, CommandError

from bookings.telegram import apply_profile, profile_texts


class Command(BaseCommand):
    help = "Set the bot's command menu, description and short description in Russian and Kyrgyz."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Print the texts without calling Telegram.")

    def handle(self, *args, **options):
        if options["dry_run"]:
            for language in ("ru", "ky"):
                texts = profile_texts(language)
                self.stdout.write(f"[{language}] {texts['short_description']}")
                self.stdout.write(texts["description"])
                for command in texts["commands"]:
                    self.stdout.write(f"  /{command.command} — {command.description}")
            return
        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        if not token:
            raise CommandError("Set TELEGRAM_BOT_TOKEN before changing the bot profile.")

        async def run():
            async with Bot(token=token) as bot:
                await apply_profile(bot)

        try:
            asyncio.run(run())
        except TokenValidationError as error:
            raise CommandError("TELEGRAM_BOT_TOKEN has an invalid format.") from error
        self.stdout.write(self.style.SUCCESS("Bot menu and descriptions updated (ru, ky). Set the photo in @BotFather."))
