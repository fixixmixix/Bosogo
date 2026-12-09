import uuid

from django.conf import settings
from django.db import models
from django.db.models import F, Q
from django.utils import timezone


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
    telegram_chat_id = models.BigIntegerField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "user"], name="unique_organization_member"
            ),
        ]

    def __str__(self):
        return f"{self.organization} · {self.user} ({self.get_role_display()})"


class Cottage(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.PROTECT)
    cleaner = models.ForeignKey(
        Membership, null=True, blank=True, on_delete=models.SET_NULL,
        limit_choices_to={"role": Membership.Role.CLEANER},
    )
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
    class Source(models.TextChoices):
        UNKNOWN = "", "Не указан"
        STOREFRONT = "storefront", "Витрина"
        PHONE = "phone", "Телефон"
        WHATSAPP = "whatsapp", "WhatsApp"
        INSTAGRAM = "instagram", "Instagram"
        OTHER = "other", "Другой источник"

    class Status(models.TextChoices):
        HOLD = "hold", "Ожидает предоплату"
        CONFIRMED = "confirmed", "Подтверждена"
        CANCELLED = "cancelled", "Отменена"
        COMPLETED = "completed", "Завершена"

    cottage = models.ForeignKey(Cottage, on_delete=models.PROTECT)
    reference = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    request_key = models.UUIDField(editable=False)
    source = models.CharField(max_length=12, choices=Source.choices, blank=True, default=Source.UNKNOWN)
    guest_name = models.CharField(max_length=100)
    guest_phone = models.CharField(max_length=25)
    check_in = models.DateField()
    check_out = models.DateField()
    total_price = models.PositiveBigIntegerField()
    prepayment_amount = models.PositiveBigIntegerField(null=True, blank=True)
    prepaid_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.HOLD)
    hold_expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(check_out__gt=F("check_in")), name="booking_dates_in_order"
            ),
            models.CheckConstraint(
                condition=Q(prepayment_amount__lte=F("total_price")),
                name="prepayment_within_total",
            ),
            models.UniqueConstraint(
                fields=["cottage", "request_key"], name="unique_cottage_booking_request"
            ),
        ]
        indexes = [
            models.Index(fields=["cottage", "status", "check_in"], name="booking_availability_idx"),
        ]

    @property
    def hold_expired(self):
        return self.status == self.Status.HOLD and self.hold_expires_at <= timezone.now()

    @property
    def amount_due(self):
        return self.total_price - (self.prepayment_amount or 0)


class CleaningTask(models.Model):
    booking = models.OneToOneField(Booking, on_delete=models.PROTECT, related_name="cleaning_task")
    cleaner = models.ForeignKey(Membership, null=True, blank=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)
    done_at = models.DateTimeField(null=True, blank=True)


class ProductEvent(models.Model):
    class Name(models.TextChoices):
        HOLD_CREATED = "hold_created", "Резервы с витрины"
        BOOKING_CONFIRMED = "booking_confirmed", "Подтверждённые брони"
        CHECKOUT_RECORDED = "checkout_recorded", "Оформленные выезды"
        CLEANING_COMPLETED = "cleaning_completed", "Завершённые уборки"

    booking = models.ForeignKey(Booking, on_delete=models.CASCADE)
    name = models.CharField(max_length=20, choices=Name.choices)
    occurred_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["booking", "name"], name="unique_booking_product_event"),
        ]


class TelegramInvite(models.Model):
    membership = models.ForeignKey(Membership, on_delete=models.CASCADE)
    digest = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True)


class TelegramNotice(models.Model):
    class Kind(models.TextChoices):
        HOLD_CREATED = "hold", "Новая заявка"
        CLEANING_CREATED = "cleaning", "Новая уборка"

    booking = models.ForeignKey(Booking, on_delete=models.CASCADE)
    recipient = models.ForeignKey(Membership, on_delete=models.CASCADE)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    sent_at = models.DateTimeField(null=True)
    failed_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["booking", "recipient", "kind"], name="unique_telegram_notice"
            ),
        ]
