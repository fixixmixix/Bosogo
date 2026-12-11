from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from bookings.management.commands.seed_demo import DEMO_COTTAGE, OLD_DEMO_NAMES
from bookings.models import Cottage, Organization
from bookings.promises import cottage_resource


class DemoCottageSeedTests(TestCase):
    def test_new_demo_cottage_has_clear_name_description_and_capacity(self):
        call_command("seed_demo", stdout=StringIO())
        cottage = Cottage.objects.get(slug="issyk-kul")
        self.assertEqual(cottage.name, DEMO_COTTAGE["name"])
        self.assertEqual(cottage_resource(cottage).guest_capacity, 4)
        page = self.client.get("/cottages/issyk-kul/")
        self.assertContains(page, "A-frame домик «Арча»", html=False)
        self.assertContains(page, "До 4 гостей")
        self.assertContains(page, "cabin/exterior-1600")
        self.assertContains(page, 'aria-roledescription="carousel"')

    def test_reseed_renames_old_demo_cottage_and_keeps_its_slug(self):
        org = Organization.objects.create(slug="bosogo-demo", name="BosoGo Demo")
        cottage = Cottage.objects.create(
            organization=org, slug="issyk-kul", name=OLD_DEMO_NAMES[0], location="Чон-Кемин",
            description="old", weekday_price=6500, weekend_price=8500, is_published=True, is_demo=True,
        )
        cottage_resource(cottage)
        call_command("seed_demo", stdout=StringIO())
        cottage.refresh_from_db()
        self.assertEqual(cottage.name, DEMO_COTTAGE["name"])
        self.assertEqual(cottage_resource(cottage).name, DEMO_COTTAGE["name"])
        self.assertEqual(cottage_resource(cottage).guest_capacity, 4)

    def test_reseed_keeps_an_owner_chosen_name(self):
        org = Organization.objects.create(slug="bosogo-demo", name="BosoGo Demo")
        Cottage.objects.create(
            organization=org, slug="issyk-kul", name="Мой дом", location="Ош",
            description="Своё описание", weekday_price=6500, weekend_price=8500, is_published=True, is_demo=True,
        )
        call_command("seed_demo", stdout=StringIO())
        cottage = Cottage.objects.get(slug="issyk-kul")
        self.assertEqual((cottage.name, cottage.description), ("Мой дом", "Своё описание"))


class DemoStorefrontAddressTests(TestCase):
    def setUp(self):
        call_command("seed_demo", stdout=StringIO())

    def test_old_address_redirects_to_the_new_one_with_its_query(self):
        response = self.client.get("/cottages/chon-kemin/?check_in=2026-12-20")
        self.assertRedirects(
            response, "/cottages/issyk-kul/?check_in=2026-12-20", fetch_redirect_response=False,
        )

    def test_demo_entry_points_at_the_new_address(self):
        self.assertRedirects(self.client.get("/demo/"), "/cottages/issyk-kul/", fetch_redirect_response=False)
