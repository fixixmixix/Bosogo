import asyncio
import os

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramUnauthorizedError
from aiogram.utils.token import TokenValidationError
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


REQUEST_TIMEOUT = 5


async def check_bot(token, expected_username):
    async with Bot(token=token) as bot:
        identity = await bot.get_me(request_timeout=REQUEST_TIMEOUT)
        if (identity.username or "").casefold() != expected_username.casefold():
            raise CommandError("The bot token does not match TELEGRAM_BOT_USERNAME.")
        webhook = await bot.get_webhook_info(request_timeout=REQUEST_TIMEOUT)
        if webhook.url:
            raise CommandError("This bot has an active webhook. Polling requires a bot without a webhook.")
        return identity.username, webhook.pending_update_count


class Command(BaseCommand):
    help = "Check the configured Telegram bot identity and polling configuration."

    def handle(self, *args, **options):
        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        username = settings.TELEGRAM_BOT_USERNAME
        if not token or not username:
            raise CommandError("Set TELEGRAM_BOT_TOKEN and TELEGRAM_BOT_USERNAME before checking the bot.")
        try:
            username, pending = asyncio.run(check_bot(token, username))
        except TokenValidationError:
            raise CommandError("TELEGRAM_BOT_TOKEN has an invalid format.") from None
        except TelegramUnauthorizedError:
            raise CommandError("Telegram rejected the configured bot token.") from None
        except (TelegramAPIError, TimeoutError):
            raise CommandError("Could not complete the Telegram API check.") from None
        self.stdout.write(f"Telegram verified @{username}. Webhook inactive. Pending updates: {pending}.")
