import json
from datetime import timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import Booking, Cottage, CottageBlock, Membership, Organization


class DatePickerAndCalendarTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_user(username="picker-owner")
        org = Organization.objects.create(name="Picker", slug="picker")
        Membership.objects.create(organization=org, user=cls.owner, role=Membership.Role.OWNER)
        cls.cottage = Cottage.objects.create(
            organization=org, name="Домик", slug="picker-cottage", location="Кемин",
            weekday_price=6000, weekend_price=8000, is_published=True,
        )
        cls.today = timezone.localdate()

    def stay(self, start, nights, status=Booking.Status.CONFIRMED, expires=None, name="Секретный гость"):
        return Booking.objects.create(
            cottage=self.cottage, request_key=uuid4(), guest_name=name, guest_phone="+0000000000",
            check_in=self.today + timedelta(days=start), check_out=self.today + timedelta(days=start + nights),
            total_price=6000 * nights, status=status,
            hold_expires_at=expires or timezone.now() + timedelta(minutes=25),
        )

    def availability(self, response):
        return json.loads(response.content.decode().split('id="availability" type="application/json">')[1].split("</script>")[0])

    def day(self, offset):
        return (self.today + timedelta(days=offset)).isoformat()

    def test_storefront_lists_taken_nights_but_not_guests(self):
        self.stay(2, 2)
        self.stay(6, 1, status=Booking.Status.HOLD)
        self.stay(8, 1, status=Booking.Status.HOLD, expires=timezone.now() - timedelta(minutes=1))
        self.stay(10, 1, status=Booking.Status.CANCELLED)
        CottageBlock.objects.create(
            cottage=self.cottage, check_in=self.today + timedelta(days=12), check_out=self.today + timedelta(days=14),
            reason=CottageBlock.Reason.choices[0][0],
        )
        response = self.client.get(reverse("storefront", args=[self.cottage.slug]))
        data = self.availability(response)
        self.assertEqual(data["busy"], [self.day(2), self.day(3), self.day(6), self.day(12), self.day(13)])
        self.assertEqual(data["until"], self.day(366))
        self.assertNotContains(response, "Секретный гость")

    def test_moving_a_booking_keeps_its_own_nights_free(self):
        moving = self.stay(3, 2)
        self.stay(7, 1)
        self.client.force_login(self.owner)
        response = self.client.get(reverse("owner_change_dates", args=[moving.reference]))
        self.assertEqual(self.availability(response)["busy"], [self.day(7)])

    def test_owner_forms_get_taken_nights_per_cottage(self):
        self.stay(1, 1)
        self.client.force_login(self.owner)
        for name in ("owner_add_booking", "owner_calendar_blocks"):
            data = self.availability(self.client.get(reverse(name)))
            self.assertEqual(data, {"field": "cottage", "sets": {str(self.cottage.pk): [self.day(1)]}})

    def test_calendar_draws_one_bar_per_stay_and_links_free_nights(self):
        long_stay = self.stay(1, 3, name="Айдай")
        self.client.force_login(self.owner)
        response = self.client.get(reverse("owner_calendar"))
        (cottage, lane), = response.context["lanes"]
        self.assertEqual([segment["span"] for segment in lane], [1, 3] + [1] * 10)
        self.assertEqual(lane[1]["occupancy"], long_stay)
        self.assertEqual(lane[1]["nights"], 3)
        self.assertContains(response, 'colspan="3"')
        self.assertContains(response, "Айдай")
        add = f'{reverse("owner_add_booking")}?cottage={self.cottage.pk}&amp;check_in={self.day(0)}'
        self.assertContains(response, add)

    def test_calendar_marks_stays_cut_by_the_window(self):
        Booking.objects.filter(pk=self.stay(0, 3).pk).update(check_in=self.today - timedelta(days=2))
        self.stay(13, 4)
        self.client.force_login(self.owner)
        (cottage, lane), = self.client.get(reverse("owner_calendar")).context["lanes"]
        self.assertTrue(lane[0]["cut_start"])
        self.assertFalse(lane[0]["cut_end"])
        self.assertTrue(lane[-1]["cut_end"])

    def test_add_booking_takes_the_night_from_the_calendar(self):
        self.client.force_login(self.owner)
        url = reverse("owner_add_booking")
        form = self.client.get(url, {"cottage": self.cottage.pk, "check_in": self.day(4)}).context["form"]
        self.assertEqual(form.initial["check_in"], self.today + timedelta(days=4))
        self.assertEqual(form.initial["check_out"], self.today + timedelta(days=5))
        for wrong in (self.day(-1), "not-a-date"):
            form = self.client.get(url, {"check_in": wrong}).context["form"]
            self.assertNotIn("check_in", form.initial)

    def test_report_presets_mark_the_chosen_period(self):
        self.client.force_login(self.owner)
        url = reverse("owner_statistics")
        default = self.client.get(url).context
        self.assertEqual([preset["label"] for preset in default["presets"] if preset["current"]], ["30 дней"])
        self.assertFalse(default["custom_period"])
        week = self.client.get(url, {"date_from": self.day(-6), "date_to": self.day(0)}).context
        self.assertEqual([preset["label"] for preset in week["presets"] if preset["current"]], ["7 дней"])
        custom = self.client.get(url, {"date_from": self.day(-3), "date_to": self.day(-1)}).context
        self.assertTrue(custom["custom_period"])

    def test_reservation_page_counts_nights(self):
        booking = self.stay(5, 3, status=Booking.Status.HOLD)
        response = self.client.get(reverse("reservation", args=[booking.reference]))
        self.assertContains(response, "3 ночи")
        self.assertContains(response, 'data-state="hold"')
        Booking.objects.filter(pk=booking.pk).update(hold_expires_at=timezone.now() - timedelta(minutes=1))
        response = self.client.get(reverse("reservation", args=[booking.reference]))
        self.assertContains(response, 'data-state="expired"')
        self.assertContains(response, "Выбрать даты заново")
