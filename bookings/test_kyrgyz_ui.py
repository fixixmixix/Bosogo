import gettext
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client, TransactionTestCase
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.formats import date_format

from .management.commands.compile_locale import parse
from .models import Cottage, Membership, Organization, Resource
from .promises import Slot, local_time
from .services import confirm_prepayment, reserve


KYRGYZ = {settings.LANGUAGE_COOKIE_NAME: "ky"}


class KyrgyzGuestPagesTests(TransactionTestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Demo", slug="demo")
        self.owner = get_user_model().objects.create_user(username="owner")
        Membership.objects.create(organization=self.org, user=self.owner, role=Membership.Role.OWNER)
        self.cottage = Cottage.objects.create(
            organization=self.org, name="Домик", slug="cottage", location="Чон-Кемин",
            weekday_price=6500, weekend_price=8500, is_published=True,
        )
        self.sauna = Resource.objects.create(organization=self.org, name="S1", kind=Resource.Kind.SAUNA)
        self.url = reverse("storefront", args=[self.cottage.slug])
        self.day = timezone.localdate() + timedelta(days=1)
        self.out = self.day + timedelta(days=1)

    def kyrgyz_client(self):
        client = Client()
        client.cookies.load(KYRGYZ)
        return client

    def test_storefront_stays_russian_by_default_and_offers_kyrgyz(self):
        response = self.client.get(self.url)

        self.assertContains(response, '<html lang="ru"')
        self.assertContains(response, "Зарезервировать даты")
        self.assertContains(response, 'value="ky"')
        self.assertContains(response, "Кыргызча")

    def test_storefront_in_kyrgyz(self):
        response = self.kyrgyz_client().get(self.url)

        self.assertContains(response, '<html lang="ky"')
        self.assertContains(response, "Күндөрдү резервдөө")
        self.assertContains(response, "Жекшемби–бейшемби")
        self.assertContains(response, ">Келүү</label>")
        self.assertContains(response, "Мончо · S1")
        self.assertContains(response, 'data-currency="сом"')
        self.assertContains(response, 'value="ru"')
        self.assertNotContains(response, "Зарезервировать даты")

    def test_language_switch_sets_cookie_and_returns_to_the_page(self):
        response = self.client.post(reverse("set_language"), {"language": "ky", "next": self.url})

        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        self.assertEqual(response.cookies[settings.LANGUAGE_COOKIE_NAME].value, "ky")
        self.assertContains(self.client.get(self.url), "Күндөрдү резервдөө")

    def test_form_errors_and_booking_rejections_are_kyrgyz(self):
        client = self.kyrgyz_client()
        invalid = client.post(self.url, {
            "check_in": self.out.isoformat(), "check_out": self.day.isoformat(),
            "guest_name": "Демо", "guest_phone": "+0000000000", "request_key": str(uuid4()),
        })
        self.assertContains(invalid, "Кетүү күнү келүү күнүнөн кийин болушу керек.", status_code=400)

        reserve(
            self.cottage.pk, check_in=self.day, check_out=self.out, guest_name="Демо",
            guest_phone="+0000000001", request_key=uuid4(),
        )
        taken = client.post(self.url, {
            "check_in": self.day.isoformat(), "check_out": self.out.isoformat(),
            "guest_name": "Демо", "guest_phone": "+0000000002", "request_key": str(uuid4()),
        })
        self.assertContains(taken, "Тандалган күндөрдүн бир бөлүгү бош эмес.", status_code=409)

    def test_busy_resource_reason_is_kyrgyz_with_the_resource_name(self):
        slot = Slot(self.sauna, local_time(self.day, 19), local_time(self.day, 21))
        reserve(
            self.cottage.pk, check_in=self.day, check_out=self.out, guest_name="Демо",
            guest_phone="+0000000001", request_key=uuid4(), services=(slot,),
        )
        other = Cottage.objects.create(
            organization=self.org, name="Второй", slug="second", weekday_price=6500, weekend_price=8500,
            is_published=True,
        )
        start = timezone.localtime(slot.start_at).strftime("%Y-%m-%dT%H:%M")
        end = timezone.localtime(slot.end_at).strftime("%Y-%m-%dT%H:%M")
        response = self.kyrgyz_client().post(reverse("storefront", args=[other.slug]), {
            "check_in": self.day.isoformat(), "check_out": self.out.isoformat(), "guest_count": 2,
            "guest_name": "Демо", "guest_phone": "+0000000002", "request_key": str(uuid4()),
            "service_resource": self.sauna.pk, "service_start": start, "service_end": end,
        })

        self.assertContains(response, "«S1» ресурсу тандалган убакта бош эмес.", status_code=409)

    def test_reservation_and_passport_in_kyrgyz(self):
        slot = Slot(self.sauna, local_time(self.day, 19), local_time(self.day, 21))
        booking = reserve(
            self.cottage.pk, check_in=self.day, check_out=self.out, guest_count=4, guest_name="Демо",
            guest_phone="+0000000001", request_key=uuid4(), services=(slot,),
        )
        client = self.kyrgyz_client()
        receipt = client.get(reverse("reservation", args=[booking.reference]))
        self.assertContains(receipt, "Күндөр резервделди")
        self.assertContains(receipt, "Бишкек убактысы менен")
        self.assertNotContains(receipt, " в ")
        with translation.override("ky"):
            month = date_format(self.day, "E")
        self.assertContains(receipt, f"{self.day.day}-{month.lower()} {self.day.year}-ж.")
        self.assertNotContains(receipt, month)

        confirm_prepayment(self.owner.pk, booking.reference, 1000)
        self.client.force_login(self.owner)
        owner_page = self.client.get(reverse("owner_booking", args=[booking.reference]))
        self.assertNotContains(owner_page, 'class="language-switch"')
        passport_url = urlsplit(owner_page.context["guest_passport"]).path

        passport = client.get(passport_url)
        self.assertContains(passport, "Брондун паспорту")
        self.assertContains(passport, "14:00дөн баштап")
        self.assertContains(passport, f"{self.day.day}-{month.lower()} {self.day.year}-ж., 14:00дөн баштап")
        self.assertContains(passport, "<dt>Мончо</dt>")
        self.assertNotContains(passport, "Паспорт брони")
        self.assertContains(Client().get(passport_url), "Паспорт брони")


    def test_owner_login_and_cabinet_stay_russian_with_the_guest_cookie(self):
        client = self.kyrgyz_client()
        login = client.get(reverse("owner_login"))
        self.assertContains(login, '<html lang="ru"')
        self.assertNotContains(login, "Мазмунга өтүү")
        self.assertNotContains(login, 'class="language-switch"')

        client.force_login(self.owner)
        cabinet = client.get(reverse("owner_home"))
        self.assertContains(cabinet, '<html lang="ru"')
        self.assertContains(cabinet, "К содержанию")
        self.assertNotContains(cabinet, "Мазмунга өтүү")
        form = client.get(reverse("owner_add_booking"))
        self.assertContains(form, ">Заезд<")
        self.assertNotContains(form, "Келүү")


class KyrgyzCatalogTests(TransactionTestCase):
    def test_compiled_catalog_matches_the_po_file(self):
        source = Path(settings.LOCALE_PATHS[0]) / "ky" / "LC_MESSAGES" / "django.po"
        expected = {key: value for key, value in parse(source).items() if key}
        with open(source.with_suffix(".mo"), "rb") as handle:
            compiled = gettext.GNUTranslations(handle)

        self.assertTrue(expected)
        for message, translation in expected.items():
            self.assertEqual(compiled.gettext(message), translation, message)


class KyrgyzPassportLabelTests(TransactionTestCase):
    """Every readiness label a guest can see on the passport has a Kyrgyz translation."""

    SAME_IN_BOTH = {"Wi-Fi", "Трансфер"}

    def test_promise_kinds_and_readiness_states_are_translated(self):
        import re
        from pathlib import Path

        from django.utils import translation

        from .models import Promise

        source = Path(__file__).with_name("readiness.py").read_text(encoding="utf-8")
        states = set(re.findall(r'return "([^"]+)", ', source))
        labels = {str(label) for _, label in Promise.Kind.choices}
        self.assertIn("Недостаточно данных", states)
        with translation.override("ky"):
            missing = sorted(
                text for text in states | labels
                if text not in self.SAME_IN_BOTH and translation.gettext(text) == text
            )
        self.assertEqual(missing, [])


class KyrgyzPromiseReasonTests(TransactionTestCase):
    """Every reason the Promise Engine can show on the storefront has a Kyrgyz translation."""

    def test_all_feasibility_reasons_are_translated(self):
        import re

        source = Path(__file__).with_name("promises.py").read_text(encoding="utf-8")
        start = source.index("def evaluate")
        body = source[start:source.index("\ndef ", start + 1)]
        self.assertNotRegex(body, r'\("[A-Z_]+", "')
        reasons = re.findall(r'gettext\(\s*"([^"]+)"', body)
        self.assertGreaterEqual(len(reasons), 10)
        with translation.override("ky"):
            missing = [text for text in reasons if translation.gettext(text) == text]
        self.assertEqual(missing, [])
