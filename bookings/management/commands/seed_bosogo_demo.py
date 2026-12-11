from datetime import timedelta
from uuid import NAMESPACE_URL, uuid5

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from bookings.models import Booking, Cottage, Membership, Resource
from bookings.promises import Slot, cottage_resource, local_time
from bookings.services import create_manual_booking


# The two guests whose evening sauna slots the outage scenario breaks.
DEMO_GUESTS = ("Айбек Сатыбалдиев", "Нуриза Абдыкалыкова")


class Command(BaseCommand):
    help = "Create reproducible Promise Engine fixtures in the existing BosoGo demo organization."

    @transaction.atomic
    def handle(self, *args, **options):
        owner = Membership.objects.filter(
            organization__slug="bosogo-demo", role=Membership.Role.OWNER,
            user__username="bosogo-owner",
        ).first()
        if not owner or not Cottage.objects.filter(organization=owner.organization, is_demo=True).exists():
            raise CommandError("Set up the local BosoGo demo owner and cottage first.")
        org = owner.organization
        cottages = []
        for name, title, capacity in (("A", "Тулпар", 8), ("B", "Ала-Арча", 12), ("C", "Көк-Жал", 12)):
            cottage, created = Cottage.objects.get_or_create(
                slug=f"bosogo-40-{name.lower()}",
                defaults={"organization": org, "name": f"Коттедж «{title}»", "location": "Чолпон-Ата, Ысык-Көл",
                          "weekday_price": 6500, "weekend_price": 8500},
            )
            # The scenario cottages look like ordinary ones (they count in statistics, no demo hints);
            # what keeps the command off real data is that the slug must belong to the demo organization.
            if cottage.organization_id != org.pk:
                raise CommandError("A demo cottage slug is already used outside the demo.")
            room = cottage_resource(cottage)
            if created:
                room.guest_capacity = capacity
                room.save(update_fields=["guest_capacity"])
            cottages.append(cottage)
        saunas = []
        for name in ("S1", "S2"):
            sauna, _ = Resource.objects.get_or_create(
                organization=org, name=f"Баня {name}", kind=Resource.Kind.SAUNA,
            )
            saunas.append(sauna)
        for name in ("Нурбек", "Айдай"):
            Resource.objects.get_or_create(organization=org, name=f"Смотритель {name}", kind=Resource.Kind.STAFF)
        day = timezone.localdate() + timedelta(days=1)
        for cottage, hour, label in zip(cottages, (17, 19), DEMO_GUESTS):
            key = uuid5(NAMESPACE_URL, f"bosogo/demo/v5/{day.isoformat()}/{label}")
            if Booking.objects.filter(cottage=cottage, request_key=key).exists():
                continue
            create_manual_booking(
                owner.user_id, cottage, check_in=day, check_out=day + timedelta(days=1),
                guest_name=label, guest_phone="+996700000000", request_key=key,
                source=Booking.Source.OTHER, guest_count=6, prepayment_amount=1000,
                services=(Slot(saunas[0], local_time(day, hour), local_time(day, hour + 2)),),
            )
        self.stdout.write("BosoGo 4.0 demo ready. Simulate failure of Баня S1 in the owner dashboard.")
