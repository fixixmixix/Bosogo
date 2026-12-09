import os
from datetime import timedelta
from uuid import NAMESPACE_URL, uuid5

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from bookings.models import Booking, Cottage, Membership, Organization
from bookings.services import stay_price


class Command(BaseCommand):
    help = "Create the demonstration cottage and optional owner and checkout fixture."

    @transaction.atomic
    def handle(self, *args, **options):
        organization, _ = Organization.objects.get_or_create(
            slug="bosogo-demo", defaults={"name": "BosoGo Demo"}
        )
        cottage, created = Cottage.objects.get_or_create(
            slug="chon-kemin",
            defaults={
                "organization": organization,
                "name": "Домик в Чон-Кемине",
                "location": "Чон-Кемин, Чуйская область",
                "description": "Выберите даты поездки и оставьте заявку на весь домик.",
                "weekday_price": 6500,
                "weekend_price": 8500,
                "is_published": True,
                "is_demo": True,
            },
        )
        self.stdout.write(f"{'Created' if created else 'Found'} demo cottage: {cottage.slug}")
        password = os.getenv("BOSOGO_DEMO_OWNER_PASSWORD")
        if not password:
            return
        if not cottage.is_demo or cottage.organization_id != organization.pk:
            raise CommandError("The local demo slug belongs to a different cottage.")

        owner, created = self.demo_member(organization, "bosogo-owner", Membership.Role.OWNER)
        if created:
            try:
                validate_password(password, owner.user)
            except ValidationError as error:
                raise CommandError("Choose a stronger BOSOGO_DEMO_OWNER_PASSWORD.") from error
            owner.user.set_password(password)
            owner.user.save(update_fields=["password"])

        cleaner, _ = self.demo_member(organization, "bosogo-cleaner", Membership.Role.CLEANER)
        cottage = Cottage.objects.select_for_update().get(pk=cottage.pk)
        if cottage.cleaner_id is None:
            cottage.cleaner = cleaner
            cottage.save(update_fields=["cleaner"])

        now = timezone.now()
        today = timezone.localdate(now)
        yesterday = today - timedelta(days=1)
        key = uuid5(NAMESPACE_URL, f"bosogo-demo/checkout/{today.isoformat()}")
        if Booking.objects.filter(cottage=cottage, request_key=key).exists():
            return
        busy = Booking.objects.filter(
            cottage=cottage, check_in__lt=today, check_out__gt=yesterday,
        ).filter(
            Q(status=Booking.Status.CONFIRMED)
            | Q(status=Booking.Status.HOLD, hold_expires_at__gt=now)
        )
        if busy.exists():
            self.stdout.write("Existing bookings overlap the demonstration checkout period.")
            return
        total_price = stay_price(cottage, yesterday, today)
        Booking.objects.create(
            cottage=cottage, request_key=key, guest_name="Демо · выезд сегодня",
            guest_phone="+0000000000", check_in=yesterday, check_out=today,
            total_price=total_price, prepayment_amount=min(2000, total_price),
            prepaid_at=now, status=Booking.Status.CONFIRMED, hold_expires_at=now,
        )

    @staticmethod
    def demo_member(organization, username, role):
        user, created = get_user_model().objects.get_or_create(username=username)
        if created:
            user.set_unusable_password()
            user.save(update_fields=["password"])
            return Membership.objects.create(organization=organization, user=user, role=role), True
        try:
            return Membership.objects.get(organization=organization, user=user, role=role), False
        except Membership.DoesNotExist as error:
            raise CommandError(f"The demo username {username} is already in use.") from error
