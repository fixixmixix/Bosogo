import uuid

from django.conf import settings
from django.db import models
from django.db.models import F, Q


class Organization(models.Model):
    name = models.CharField(max_length=120)
    slug = models.SlugField(unique=True)

    def __str__(self):
        return self.name


class Membership(models.Model):
    class Role(models.TextChoices):
        OWNER = "owner", "Владелец"
        CLEANER = "cleaner", "Смотритель"

    organization = models.ForeignKey(Organization, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    role = models.CharField(max_length=10, choices=Role.choices)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "user"], name="unique_organization_member"
            ),
        ]


class Cottage(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.PROTECT)
    name = models.CharField(max_length=120)
    slug = models.SlugField(unique=True)
    location = models.CharField(max_length=120)
    description = models.TextField()
    weekday_price = models.PositiveIntegerField()
    weekend_price = models.PositiveIntegerField()
    is_published = models.BooleanField(default=False)
    is_demo = models.BooleanField(default=False)

    def __str__(self):
        return self.name


class Booking(models.Model):
    class Status(models.TextChoices):
        HOLD = "hold", "Ожидает предоплату"
        CONFIRMED = "confirmed", "Подтверждена"
        CANCELLED = "cancelled", "Отменена"
        COMPLETED = "completed", "Завершена"

    cottage = models.ForeignKey(Cottage, on_delete=models.PROTECT)
    reference = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    request_key = models.UUIDField(editable=False)
    guest_name = models.CharField(max_length=100)
    guest_phone = models.CharField(max_length=25)
    check_in = models.DateField()
    check_out = models.DateField()
    total_price = models.PositiveBigIntegerField()
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.HOLD)
    hold_expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(check_out__gt=F("check_in")), name="booking_dates_in_order"
            ),
            models.UniqueConstraint(
                fields=["cottage", "request_key"], name="unique_cottage_booking_request"
            ),
        ]
        indexes = [
            models.Index(fields=["cottage", "status", "check_in"], name="booking_availability_idx"),
        ]
