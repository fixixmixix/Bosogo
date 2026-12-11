import os
from datetime import timedelta
from uuid import NAMESPACE_URL, uuid5

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from bookings.demo_address import DEMO_SLUG
from bookings.models import Booking, Cottage, CottageBlock, Membership, Organization
from bookings.services import active_blocks, blocking_bookings, stay_price
from bookings.promises import cottage_resource, reserve_promises


OLD_DEMO_NAMES = ("Домик в Чон-Кемине", "Гостевой дом «Арча»")
DEMO_COTTAGE = {
    "name": "A-frame домик «Арча»",
    "location": "Кеминский район, Чуйская область",
    "description": (
        "Отдельный A-frame домик в лесу: гостиная с панорамными окнами, обеденная зона, "
        "спальня на втором ярусе и терраса с костровищем. До 4 гостей. "
        "Заезд с 14:00, выезд до 12:00."
    ),
}
DEMO_GUEST_CAPACITY = 4


class Command(BaseCommand):
    help = "Create the demonstration cottage and optional owner and checkout fixture."

    @transaction.atomic
    def handle(self, *args, **options):
        organization, _ = Organization.objects.get_or_create(
            slug="bosogo-demo", defaults={"name": "BosoGo Demo"}
        )
        cottage, created = Cottage.objects.get_or_create(
            slug=DEMO_SLUG,
            defaults={
                "organization": organization,
                **DEMO_COTTAGE,
                "weekday_price": 6500,
                "weekend_price": 8500,
                "is_published": True,
                "is_demo": True,
            },
        )
        if cottage.is_demo and cottage.organization_id == organization.pk:
            self.refresh_demo_cottage(cottage)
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
        busy = blocking_bookings(
            Booking.objects.filter(cottage=cottage), check_in=yesterday, check_out=today, now=now,
        )
        closed = active_blocks(CottageBlock.objects.filter(cottage=cottage), check_in=yesterday, check_out=today)
        if busy.exists() or closed.exists() or not cottage_resource(cottage).is_active:
            self.stdout.write("The demonstration checkout period is unavailable.")
            return
        total_price = stay_price(cottage, yesterday, today)
        booking = Booking.objects.create(
            cottage=cottage, request_key=key, guest_name="Демо · выезд сегодня",
            guest_phone="+0000000000", check_in=yesterday, check_out=today,
            total_price=total_price, prepayment_amount=min(2000, total_price),
            prepaid_at=now, status=Booking.Status.CONFIRMED, hold_expires_at=now,
        )
        reserve_promises(booking, require_future=False)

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

    def refresh_demo_cottage(self, cottage):
        """Move a demo cottage seeded under an earlier name to the current one; keep owner edits."""
        resource = cottage_resource(cottage)
        if cottage.name in OLD_DEMO_NAMES:
            if resource.name == cottage.name:
                resource.name = DEMO_COTTAGE["name"]
            resource.guest_capacity = DEMO_GUEST_CAPACITY
            for field, value in DEMO_COTTAGE.items():
                setattr(cottage, field, value)
            cottage.save(update_fields=[*DEMO_COTTAGE])
            resource.save(update_fields=["name", "guest_capacity"])
        elif resource.guest_capacity is None:
            resource.guest_capacity = DEMO_GUEST_CAPACITY
            resource.save(update_fields=["guest_capacity"])
