from datetime import timedelta
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone, translation

from .models import Booking, Cottage, Membership, Organization, TelegramNotice
from .notifications import claim_notice, issue_invite, link_chat
from .telegram import choose_language, profile_texts, send_notice, set_language, show_help, start


class TelegramLanguageAndLookTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.org = Organization.objects.create(name="Чон-Кемин & Co", slug="demo")
        cls.owner = get_user_model().objects.create_user(username="owner")
        cls.member = Membership.objects.create(organization=cls.org, user=cls.owner, role=Membership.Role.OWNER)
        cls.cottage = Cottage.objects.create(
            organization=cls.org, name="Домик <А>", slug="cottage", weekday_price=6500, weekend_price=8500,
        )

    def link(self, language=None):
        self.assertEqual(link_chat(issue_invite(self.member.pk, language), 500), self.org.name)
        self.member.refresh_from_db()

    def hold_notice(self):
        today = timezone.localdate()
        booking = Booking.objects.create(
            cottage=self.cottage, request_key=uuid4(), guest_name="Гость", guest_phone="0700123456",
            check_in=today, check_out=today + timedelta(days=2), total_price=13000,
            hold_expires_at=timezone.now() + timedelta(minutes=25),
        )
        TelegramNotice.objects.create(booking=booking, recipient=self.member, kind=TelegramNotice.Kind.HOLD_CREATED)
        return booking, claim_notice()

    def test_invite_from_a_kyrgyz_cabinet_makes_the_bot_speak_kyrgyz(self):
        self.client.force_login(self.owner)
        with override_settings(TELEGRAM_BOT_USERNAME="bosogo_test_bot"):
            self.client.cookies["django_language"] = "ky"
            self.client.post(reverse("owner_telegram"), {"membership": self.member.pk})
        self.member.refresh_from_db()
        self.assertEqual(self.member.telegram_language, "ky")

        self.link()
        booking, notice = self.hold_notice()
        bot = Mock(send_message=AsyncMock())
        async_to_sync(send_notice)(bot, notice)
        args, kwargs = bot.send_message.await_args
        self.assertEqual(args[0], 500)
        self.assertIn("үчүн жаңы арыз", args[1])
        self.assertIn("Домик &lt;А&gt;", args[1])
        self.assertEqual(kwargs["parse_mode"], "HTML")

    @override_settings(BOSOGO_PUBLIC_URL="https://bosogo.example")
    def test_new_request_has_a_button_into_the_cabinet(self):
        self.link("ru")
        booking, notice = self.hold_notice()
        bot = Mock(send_message=AsyncMock())
        async_to_sync(send_notice)(bot, notice)
        button = bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(button.text, "Открыть заявку")
        self.assertEqual(button.url, f"https://bosogo.example/owner/bookings/{booking.reference}/")
        self.assertIn("Новая заявка на Домик &lt;А&gt;.", bot.send_message.await_args.args[1])

    def test_new_request_without_public_address_has_no_link_button(self):
        self.link("ru")
        _booking, notice = self.hold_notice()
        bot = Mock(send_message=AsyncMock())
        async_to_sync(send_notice)(bot, notice)
        self.assertIsNone(bot.send_message.await_args.kwargs["reply_markup"])

    def test_language_command_switches_every_reply(self):
        self.link("ru")
        message = Mock(chat=Mock(id=500), answer=AsyncMock())
        async_to_sync(choose_language)(message)
        keyboard = message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0]
        self.assertEqual([button.callback_data for button in keyboard], ["lang:ru", "lang:ky"])
        self.assertTrue(keyboard[0].text.startswith("✓"))

        callback = Mock(data="lang:ky", message=Mock(chat=Mock(id=500), edit_text=AsyncMock()), answer=AsyncMock())
        async_to_sync(set_language)(callback)
        callback.answer.assert_awaited_with("Боттун тили: кыргызча.")
        self.member.refresh_from_db()
        self.assertEqual(self.member.telegram_language, "ky")

        async_to_sync(show_help)(message)
        self.assertIn("үйлөрүңүз боюнча", message.answer.await_args.args[0])

    def test_language_buttons_need_a_linked_chat(self):
        callback = Mock(data="lang:ky", message=Mock(chat=Mock(id=999)), answer=AsyncMock())
        async_to_sync(set_language)(callback)
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])

    def test_start_without_a_link_explains_how_to_connect(self):
        message = Mock(chat=Mock(id=777), answer=AsyncMock())
        async_to_sync(start)(message, Mock(args=None))
        text = message.answer.await_args.args[0]
        self.assertIn("/tasks", text)
        self.assertIn("Ещё → Telegram", text)

    def test_start_with_a_link_greets_in_the_cabinet_language(self):
        token = issue_invite(self.member.pk, "ky")
        message = Mock(chat=Mock(id=500), answer=AsyncMock())
        async_to_sync(start)(message, Mock(args=token))
        text = message.answer.await_args.args[0]
        self.assertIn("Чон-Кемин &amp; Co", text)
        self.assertIn("менен туташты", text)

    def test_profile_has_menu_and_descriptions_in_both_languages(self):
        before = translation.get_language()
        ru, ky = profile_texts("ru"), profile_texts("ky")
        self.assertEqual(translation.get_language(), before)
        self.assertEqual([c.command for c in ru["commands"]], ["today", "tasks", "ready", "outage", "language", "help"])
        self.assertNotEqual(ru["description"], ky["description"])
        self.assertLessEqual(len(ru["short_description"]), 120)
        self.assertLessEqual(len(ky["short_description"]), 120)
        self.assertLessEqual(len(ky["description"]), 512)

    @override_settings(TELEGRAM_BOT_USERNAME="bosogo_test_bot")
    def test_cabinet_page_names_the_bot_and_shows_the_language(self):
        self.link("ky")
        self.client.force_login(self.owner)
        page = self.client.post(reverse("owner_telegram"), {"membership": self.member.pk})
        self.assertContains(page, "https://t.me/bosogo_test_bot")
        self.assertContains(page, "Открыть в Telegram")
        self.assertContains(page, "data-copy-value")
        self.assertContains(page, "Кыргызча")

    @override_settings(BOSOGO_PUBLIC_URL="https://bosogo.example")
    def test_today_command_lists_arrivals_and_reserves(self):
        self.link("ru")
        _booking, _notice = self.hold_notice()
        today = timezone.localdate()
        Booking.objects.create(
            cottage=self.cottage, request_key=uuid4(), guest_name="Гость 2", guest_phone="0700123457",
            check_in=today, check_out=today + timedelta(days=1), total_price=6500,
            status=Booking.Status.CONFIRMED, hold_expires_at=timezone.now(),
        )
        from .telegram import show_today

        message = Mock(chat=Mock(id=500), answer=AsyncMock())
        async_to_sync(show_today)(message)
        text = message.answer.await_args.args[0]
        self.assertIn("<b>Заезды</b> · 1", text)
        self.assertIn("<b>Ждут предоплату</b> · 1", text)
        self.assertNotIn("0700123457", text)
        self.assertEqual(message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].url, "https://bosogo.example/owner/")

        stranger = Mock(chat=Mock(id=999), answer=AsyncMock())
        async_to_sync(show_today)(stranger)
        self.assertIn("Сначала подключите", stranger.answer.await_args.args[0])

    def test_morning_summary_is_sent_once_after_eight(self):
        from datetime import datetime
        from unittest.mock import patch

        from .promises import LOCAL
        from .telegram import claim_digests, send_digests

        self.link("ky")
        self.hold_notice()
        today = timezone.localdate()
        early = datetime.combine(today, datetime.min.time().replace(hour=7, minute=59), tzinfo=LOCAL)
        late = early.replace(hour=8, minute=1)
        self.assertEqual(claim_digests(early), [])

        bot = Mock(send_message=AsyncMock())
        with patch("bookings.telegram.claim_digests", side_effect=lambda: claim_digests(late)):
            async_to_sync(send_digests)(bot)
            async_to_sync(send_digests)(bot)
        self.assertEqual(bot.send_message.await_count, 1)
        args, kwargs = bot.send_message.await_args
        self.assertEqual(args[0], 500)
        self.assertIn("Кутман таң", args[1])
        self.assertIn("Алдын ала төлөм күтүүдө", args[1])

    def test_morning_summary_skips_quiet_days_cleaners_and_opt_outs(self):
        from datetime import datetime

        from .promises import LOCAL
        from .telegram import claim_digests, today_text

        self.link("ru")
        late = datetime.combine(timezone.localdate(), datetime.min.time().replace(hour=9), tzinfo=LOCAL)
        self.assertIsNone(today_text(500, morning=True))
        Membership.objects.filter(pk=self.member.pk).update(telegram_digest=False)
        self.assertEqual(claim_digests(late), [])
        Membership.objects.filter(pk=self.member.pk).update(telegram_digest=True, role=Membership.Role.CLEANER)
        self.assertEqual(claim_digests(late), [])

    def test_owner_can_switch_the_morning_summary_off(self):
        self.link("ru")
        self.client.force_login(self.owner)
        page = self.client.get(reverse("owner_telegram"))
        self.assertContains(page, "Выключить сводку в 8:00")
        self.client.post(reverse("owner_telegram"), {"membership": self.member.pk, "action": "digest-off"})
        self.member.refresh_from_db()
        self.assertFalse(self.member.telegram_digest)
        self.assertContains(self.client.get(reverse("owner_telegram")), "Включить сводку в 8:00")
