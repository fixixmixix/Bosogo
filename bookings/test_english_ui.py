import gettext
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client, TransactionTestCase
from django.urls import reverse
from django.utils import timezone, translation

from .management.commands.compile_locale import parse
from .management.commands.seed_demo import DEMO_COTTAGE
from .models import Booking, Cottage, Membership, Organization, Resource
from .templatetags.guest_text import guest_resource_name, money


ENGLISH = {settings.LANGUAGE_COOKIE_NAME: "en"}
LOCALE = Path(settings.LOCALE_PATHS[0])


class EnglishGuestPagesTests(TransactionTestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Demo", slug="demo")
        self.owner = get_user_model().objects.create_user(username="owner")
        Membership.objects.create(organization=self.org, user=self.owner, role=Membership.Role.OWNER)
        self.cottage = Cottage.objects.create(
            organization=self.org, name="Домик у реки", slug="cottage", location="Чон-Кемин",
            weekday_price=6500, weekend_price=18500, is_published=True,
        )
        Resource.objects.create(organization=self.org, name="Демо-баня S1", kind=Resource.Kind.SAUNA)
        self.url = reverse("storefront", args=[self.cottage.slug])
        self.client.cookies.load(ENGLISH)

    def test_storefront_in_english_keeps_the_owner_text(self):
        response = self.client.get(self.url)

        self.assertContains(response, '<html lang="en"')
        self.assertContains(response, "Hold these dates")
        self.assertContains(response, ">Check-in</label>")
        self.assertContains(response, "Sauna · S1")
        self.assertContains(response, "18,500 som")
        self.assertContains(response, 'data-currency="som"')
        self.assertContains(response, "Домик у реки")
        self.assertNotContains(response, "Зарезервировать даты")

    def test_switch_offers_three_languages_and_marks_the_current_one(self):
        response = self.client.get(self.url)

        for code, short in (("ru", "РУ"), ("ky", "КЫ"), ("en", "EN")):
            self.assertContains(response, f'value="{code}" type="submit" lang="{code}"')
            self.assertContains(response, f">{short}</button>")
        self.assertContains(response, 'title="English" aria-label="English" aria-current="true"')
        self.assertContains(Client().get(self.url), 'title="Русский" aria-label="Русский" aria-current="true"')

    def test_switching_to_english_sets_the_cookie(self):
        response = Client().post(reverse("set_language"), {"language": "en", "next": self.url})

        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        self.assertEqual(response.cookies[settings.LANGUAGE_COOKIE_NAME].value, "en")

    def test_an_english_browser_gets_english_guest_pages_and_a_russian_cabinet(self):
        browser = Client(HTTP_ACCEPT_LANGUAGE="en-US,en;q=0.9")
        self.assertContains(browser.get(self.url), '<html lang="en"')

        browser.force_login(self.owner)
        cabinet = browser.get(reverse("owner_home"))
        self.assertContains(cabinet, '<html lang="ru"')
        self.assertNotContains(cabinet, "Skip to content")

    def test_form_errors_are_english(self):
        day = timezone.localdate() + timedelta(days=2)
        response = self.client.post(self.url, {
            "check_in": day.isoformat(), "check_out": (day - timedelta(days=1)).isoformat(),
            "guest_name": "Demo", "guest_phone": "+0000000000", "request_key": str(uuid4()),
        })

        self.assertContains(response, "Check-out must be after check-in.", status_code=400)

    def test_reservation_page_in_english_with_a_link_to_keep(self):
        day = timezone.localdate() + timedelta(days=3)
        created = self.client.post(self.url, {
            "check_in": day.isoformat(), "check_out": (day + timedelta(days=2)).isoformat(),
            "guest_name": "Demo", "guest_phone": "+0000000001", "request_key": str(uuid4()),
        })
        booking = Booking.objects.get()
        response = self.client.get(created["Location"])

        self.assertContains(response, "Your dates are on hold")
        self.assertContains(response, "2 nights")
        self.assertContains(response, f"{booking.total_price:,} som")
        self.assertContains(response, "Link to your request")
        self.assertContains(response, f'value="http://testserver/reservation/{booking.reference}/"')
        self.assertContains(response, f"{day:%b} {day.day}")

    def test_demo_cabin_text_is_translated(self):
        self.cottage.__dict__.update(DEMO_COTTAGE)
        self.cottage.save()

        response = self.client.get(self.url)

        self.assertContains(response, "Archa A-frame cabin")
        self.assertContains(response, "Kemin District, Chuy Region")
        self.assertContains(response, "A private A-frame cabin in the forest")


class GuestTextFilterTests(TransactionTestCase):
    def test_money_groups_thousands_for_each_language(self):
        with translation.override("ru"):
            self.assertEqual(money(26000), "26\xa0000")
        with translation.override("ky"):
            self.assertEqual(money(1500), "1\xa0500")
        with translation.override("en"):
            self.assertEqual(money(26000), "26,000")
        self.assertEqual(money(""), "")

    def test_demo_sauna_name(self):
        with translation.override("en"):
            self.assertEqual(guest_resource_name("Демо-баня S2"), "Sauna · S2")
            self.assertEqual(guest_resource_name("Баня у озера"), "Баня у озера")
        with translation.override("ky"):
            self.assertEqual(guest_resource_name("Демо-баня S1"), "Мончо · S1")
            self.assertEqual(guest_resource_name("Баня S2"), "Мончо · S2")


class EnglishCatalogTests(TransactionTestCase):
    def test_compiled_catalog_matches_the_po_file(self):
        source = LOCALE / "en" / "LC_MESSAGES" / "django.po"
        expected = {key: value for key, value in parse(source).items() if key}
        with open(source.with_suffix(".mo"), "rb") as handle:
            compiled = gettext.GNUTranslations(handle)

        self.assertTrue(expected)
        for message, text in expected.items():
            self.assertEqual(compiled.gettext(message), text, message)

    def test_every_english_message_also_has_kyrgyz(self):
        # Kyrgyz covers the guest pages and the owner cabinet; English only the guest pages.
        english = parse(LOCALE / "en" / "LC_MESSAGES" / "django.po")
        kyrgyz = parse(LOCALE / "ky" / "LC_MESSAGES" / "django.po")

        self.assertEqual(sorted(set(english) - set(kyrgyz)), [])


class NightsLabelTests(TransactionTestCase):
    def test_english_has_one_and_many(self):
        from .views import nights_label

        with translation.override("en"):
            self.assertEqual([nights_label(n) for n in (1, 2, 5, 21)], ["1 night", "2 nights", "5 nights", "21 nights"])
        with translation.override("ru"):
            self.assertEqual([nights_label(n) for n in (1, 3, 5, 21)], ["1 ночь", "3 ночи", "5 ночей", "21 ночь"])
