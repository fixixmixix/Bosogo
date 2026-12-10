from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramUnauthorizedError
from aiogram.methods import GetMe
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings


@override_settings(TELEGRAM_BOT_USERNAME="BosoGoDemoBot")
class TelegramBotCheckTests(SimpleTestCase):
    def setUp(self):
        token = patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "12345:fixture-token"})
        token.start()
        self.addCleanup(token.stop)
        bot = patch("bookings.management.commands.telegram_bot_check.Bot")
        factory = bot.start()
        self.addCleanup(bot.stop)
        self.client = factory.return_value.__aenter__.return_value
        self.client.get_me = AsyncMock(return_value=SimpleNamespace(username="bosogodemobot"))
        self.client.get_webhook_info = AsyncMock(return_value=SimpleNamespace(url="", pending_update_count=2))

    def test_checks_identity_and_webhook(self):
        output = StringIO()
        call_command("telegram_bot_check", stdout=output)
        self.assertIn("@bosogodemobot", output.getvalue())
        self.assertIn("Pending updates: 2", output.getvalue())
        self.client.get_me.assert_awaited_once_with(request_timeout=5)
        self.client.get_webhook_info.assert_awaited_once_with(request_timeout=5)

    def test_rejects_token_for_another_bot_without_checking_webhook(self):
        self.client.get_me.return_value.username = "another_bot"
        with self.assertRaisesMessage(CommandError, "does not match"):
            call_command("telegram_bot_check")
        self.client.get_webhook_info.assert_not_awaited()

    def test_rejects_active_webhook_without_disclosing_url(self):
        self.client.get_webhook_info.return_value.url = "https://example.org/private-hook"
        with self.assertRaises(CommandError) as error:
            call_command("telegram_bot_check")
        self.assertIn("active webhook", str(error.exception))
        self.assertNotIn("private-hook", str(error.exception))

    def test_hides_upstream_error_details(self):
        self.client.get_me.side_effect = TelegramUnauthorizedError(method=GetMe(), message="private-token")
        with self.assertRaises(CommandError) as error:
            call_command("telegram_bot_check")
        self.assertIn("rejected", str(error.exception))
        self.assertNotIn("private-token", str(error.exception))
        self.assertTrue(error.exception.__suppress_context__)
