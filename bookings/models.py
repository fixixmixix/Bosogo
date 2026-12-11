import uuid

from django.conf import settings
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import DateTimeRangeField, RangeOperators
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import BigIntegerField, Case, F, Func, Q, Sum, When
from django.utils import timezone
from django.utils.translation import gettext_lazy as _


class Organization(models.Model):
    name = models.CharField(max_length=120)
    slug = models.SlugField(unique=True)

    def __str__(self):
        return self.name


class OrganizationSubscription(models.Model):
    class Status(models.TextChoices):
        TRIAL = "trial", _("Пробный период")
        ACTIVE = "active", _("Активна")
        GRACE = "grace", _("Льготный период")
        EXPIRED = "expired", _("Срок истёк")

    organization = models.OneToOneField(Organization, on_delete=models.CASCADE, related_name="subscription")
    plan_name = models.CharField(_("Тариф"), max_length=80)
    monthly_price_per_cottage = models.PositiveBigIntegerField(_("Сом за объект в месяц"), null=True, blank=True)
    trial_ends_on = models.DateField(_("Пробный период по"), null=True, blank=True)
    paid_from = models.DateField(_("Активный период с"), null=True, blank=True)
    paid_through = models.DateField(_("Активный период по"), null=True, blank=True)
    grace_days = models.PositiveSmallIntegerField(_("Дней льготного периода"), default=0)
    pause_public_on_expiry = models.BooleanField(_("Приостанавливать заявки после истечения срока"), default=False)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(trial_ends_on__isnull=False) | Q(paid_through__isnull=False),
                name="subscription_has_end_date",
            ),
            models.CheckConstraint(
                condition=Q(paid_from__isnull=True) | Q(paid_through__isnull=False, paid_through__gte=F("paid_from")),
                name="subscription_paid_dates_order",
            ),
        ]

    def status_on(self, day):
        if self.paid_through and day <= self.paid_through and (self.paid_from is None or day >= self.paid_from):
            return self.Status.ACTIVE
        if self.trial_ends_on and day <= self.trial_ends_on:
            return self.Status.TRIAL
        ended_on = max(
            (value for value in (self.paid_through, self.trial_ends_on) if value is not None and value < day),
            default=None,
        )
        if ended_on and (day - ended_on).days <= self.grace_days:
            return self.Status.GRACE
        return self.Status.EXPIRED

    def public_reservations_paused(self, day):
        return self.pause_public_on_expiry and self.status_on(day) == self.Status.EXPIRED

    def __str__(self):
        return str(self.organization)


class SubscriptionPayment(models.Model):
    subscription = models.ForeignKey(OrganizationSubscription, on_delete=models.PROTECT, related_name="payments")
    reference = models.CharField(_("Номер операции"), max_length=100)
    amount = models.PositiveBigIntegerField(_("Получено, сом"))
    period_start = models.DateField(_("Период с"))
    period_end = models.DateField(_("Период по"))
    confirmed_at = models.DateTimeField(_("Подтверждено"), default=timezone.now)
    confirmed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["subscription", "reference"], name="unique_subscription_payment_ref"),
            models.CheckConstraint(condition=Q(amount__gt=0), name="subscription_payment_positive"),
            models.CheckConstraint(
                condition=Q(period_end__gte=F("period_start")), name="subscription_payment_dates_order",
            ),
        ]


class Membership(models.Model):
    class Role(models.TextChoices):
        OWNER = "owner", _("Владелец")
        MANAGER = "manager", _("Менеджер")
        CLEANER = "cleaner", _("Смотритель")

    organization = models.ForeignKey(Organization, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    role = models.CharField(max_length=10, choices=Role.choices)
    telegram_chat_id = models.BigIntegerField(null=True, blank=True)
    # Language of the bot's messages to this member: set from the cabinet when the link is
    # issued, changed with /language in the bot.
    telegram_language = models.CharField(
        _("Язык Telegram"), max_length=2, choices=[("ru", "Русский"), ("ky", "Кыргызча")], default="ru",
    )
    # Morning summary of the day from the bot (owners and managers), at most once a day.
    telegram_digest = models.BooleanField(_("Утренняя сводка в Telegram"), default=True)
    telegram_digest_sent_on = models.DateField(null=True, blank=True, editable=False)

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
    requested_prepayment_amount = models.PositiveBigIntegerField(null=True, blank=True)
    prepayment_instructions = models.TextField(max_length=500, blank=True, default="", db_default="")
    # Shown to guests with a live reserve or a confirmed booking, so they can call or write the owner.
    contact_phone = models.CharField(max_length=32, blank=True, default="", db_default="")
    is_published = models.BooleanField(default=False)
    is_demo = models.BooleanField(default=False)
    calendar_feed_key = models.UUIDField(null=True, unique=True, editable=False)
    weather_latitude = models.DecimalField(
        max_digits=7, decimal_places=4, null=True, blank=True,
        validators=[MinValueValidator(-90), MaxValueValidator(90)],
    )
    weather_longitude = models.DecimalField(
        max_digits=7, decimal_places=4, null=True, blank=True,
        validators=[MinValueValidator(-180), MaxValueValidator(180)],
    )

    def __str__(self):
        return self.name


class CottageRateChange(models.Model):
    cottage = models.ForeignKey(Cottage, on_delete=models.CASCADE, related_name="rate_changes")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    previous_weekday_price = models.PositiveIntegerField()
    previous_weekend_price = models.PositiveIntegerField()
    weekday_price = models.PositiveIntegerField()
    weekend_price = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    @classmethod
    def from_cottage(cls, cottage, actor, previous_prices):
        return cls(
            cottage=cottage, actor=actor,
            previous_weekday_price=previous_prices[0], previous_weekend_price=previous_prices[1],
            weekday_price=cottage.weekday_price, weekend_price=cottage.weekend_price,
        )


class WeatherSnapshot(models.Model):
    latitude = models.DecimalField(max_digits=7, decimal_places=4)
    longitude = models.DecimalField(max_digits=7, decimal_places=4)
    source_updated_at = models.DateTimeField(null=True)
    checked_at = models.DateTimeField(null=True)
    next_request_at = models.DateTimeField(null=True)
    last_modified = models.CharField(max_length=100, blank=True)
    forecast = models.JSONField(default=list)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["latitude", "longitude"], name="weather_snapshot_location"),
        ]


class Booking(models.Model):
    class Source(models.TextChoices):
        UNKNOWN = "", _("Не указан")
        STOREFRONT = "storefront", _("Витрина")
        PHONE = "phone", _("Телефон")
        WHATSAPP = "whatsapp", "WhatsApp"
        INSTAGRAM = "instagram", "Instagram"
        PARTNER = "partner", _("Партнёр")
        OTHER = "other", _("Другой источник")

    class Status(models.TextChoices):
        HOLD = "hold", _("Ожидает предоплату")
        CONFIRMED = "confirmed", _("Подтверждена")
        CANCELLED = "cancelled", _("Отменена")
        COMPLETED = "completed", _("Завершена")

    cottage = models.ForeignKey(Cottage, on_delete=models.PROTECT)
    reference = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    request_key = models.UUIDField(editable=False)
    source = models.CharField(max_length=12, choices=Source.choices, blank=True, default=Source.UNKNOWN)
    guest_name = models.CharField(max_length=100)
    guest_phone = models.CharField(max_length=25)
    guest_count = models.PositiveSmallIntegerField(null=True, blank=True)
    planned_cleaning_start = models.DateTimeField(null=True, blank=True)
    guest_anonymized_at = models.DateTimeField(null=True, blank=True)
    guest_anonymized_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
    )
    check_in = models.DateField()
    check_out = models.DateField()
    total_price = models.PositiveBigIntegerField()
    prepayment_amount = models.PositiveBigIntegerField(null=True, blank=True)
    requested_prepayment_amount = models.PositiveBigIntegerField(null=True, blank=True)
    prepayment_instructions = models.TextField(max_length=500, blank=True, default="", db_default="")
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
    def can_anonymize_guest(self):
        if self.guest_anonymized_at or self.status not in (self.Status.CANCELLED, self.Status.COMPLETED):
            return False
        cleaning = getattr(self, "cleaning_task", None)
        transfer = getattr(self, "late_transfer", None)
        return (cleaning is None or cleaning.done_at is not None) and (
            transfer is None or transfer.resolved_at is not None
        ) and self.deposit_balance == 0

    @property
    def deposit_balance(self):
        return self.deposit_movements.aggregate(balance=Sum(BookingDepositMovement.balance_delta(), default=0))["balance"]

    @property
    def amount_paid(self):
        supplements = self.payments.aggregate(total=Sum(BookingPayment.net_amount(), default=0))["total"]
        return (self.prepayment_amount or 0) + supplements

    @property
    def amount_due(self):
        return self.total_price - self.amount_paid


class BookingPayment(models.Model):
    class Kind(models.TextChoices):
        SUPPLEMENT = "supplement", _("Доплата")
        REFUND = "refund", _("Возврат за проживание")

    @classmethod
    def net_amount(cls, prefix=""):
        return Case(
            When(**{f"{prefix}kind": cls.Kind.REFUND}, then=-F(f"{prefix}amount")),
            default=F(f"{prefix}amount"), output_field=BigIntegerField(),
        )

    class Method(models.TextChoices):
        CASH = "cash", _("Наличные")
        TRANSFER = "transfer", _("Перевод")
        OTHER = "other", _("Другой способ")

    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.SUPPLEMENT, db_default=Kind.SUPPLEMENT)
    note = models.CharField(max_length=250, blank=True, default="", db_default="")
    booking = models.ForeignKey(Booking, on_delete=models.PROTECT, related_name="payments")
    request_key = models.UUIDField(editable=False)
    amount = models.PositiveBigIntegerField()
    method = models.CharField(max_length=10, choices=Method.choices)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(amount__gt=0), name="booking_payment_positive"),
            models.CheckConstraint(condition=Q(kind__in=["supplement", "refund"]), name="booking_payment_kind"),
            models.UniqueConstraint(fields=["booking", "request_key"], name="unique_booking_payment_request"),
        ]


class BookingDepositMovement(models.Model):
    class Kind(models.TextChoices):
        RECEIVED = "received", _("Получение")
        REFUNDED = "refunded", _("Возврат")
        RETAINED = "retained", _("Удержание")

    booking = models.ForeignKey(Booking, on_delete=models.PROTECT, related_name="deposit_movements")
    request_key = models.UUIDField(editable=False)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    amount = models.PositiveBigIntegerField()
    note = models.CharField(max_length=250, blank=True)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(amount__gt=0), name="deposit_movement_positive"),
            models.CheckConstraint(
                condition=Q(kind__in=["received", "refunded", "retained"]), name="deposit_movement_kind",
            ),
            models.UniqueConstraint(fields=["booking", "request_key"], name="unique_deposit_movement_request"),
        ]

    @classmethod
    def balance_delta(cls):
        return Case(
            When(kind=cls.Kind.RECEIVED, then=F("amount")),
            default=-F("amount"),
            output_field=BigIntegerField(),
        )


class LateTransfer(models.Model):
    booking = models.OneToOneField(Booking, on_delete=models.PROTECT, related_name="late_transfer")
    amount = models.PositiveBigIntegerField()
    reason = models.CharField(max_length=250)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+",
    )
    recorded_at = models.DateTimeField(auto_now_add=True)
    replacement = models.OneToOneField(
        Booking, null=True, blank=True, on_delete=models.PROTECT, related_name="applied_late_transfer",
    )
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+",
    )
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(amount__gt=0), name="late_transfer_positive"),
            models.CheckConstraint(
                condition=Q(replacement__isnull=True) | Q(resolved_at__isnull=False),
                name="late_transfer_replacement_resolved",
            ),
        ]

    @property
    def refunded(self):
        return self.resolved_at is not None and self.replacement_id is None


class CottageCalendarSource(models.Model):
    class State(models.TextChoices):
        SYNCED = "synced", _("Обновлено")
        CONFLICT = "conflict", _("Конфликт с бронями или резервами")
        UNAVAILABLE = "unavailable", _("Источник недоступен")
        INVALID = "invalid", _("Файл календаря не поддерживается")
        REVOKED = "revoked", _("Доступ подключившего владельца отозван")

    cottage = models.OneToOneField(Cottage, on_delete=models.CASCADE, related_name="calendar_source")
    url = models.URLField(max_length=2048)
    configured_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    state = models.CharField(max_length=12, choices=State.choices)
    next_sync_at = models.DateTimeField(null=True, db_index=True)
    last_attempt_at = models.DateTimeField(null=True)
    last_success_at = models.DateTimeField(null=True)
    conflict_spans = models.JSONField(default=list, blank=True, db_default=models.Value([], output_field=models.JSONField()))


class CottageBlock(models.Model):
    class Reason(models.TextChoices):
        MAINTENANCE = "maintenance", _("Ремонт или обслуживание")
        PERSONAL = "personal", _("Личное использование")
        OTHER = "other", _("Другая причина")

    cottage = models.ForeignKey(Cottage, on_delete=models.PROTECT)
    check_in = models.DateField()
    check_out = models.DateField()
    reason = models.CharField(max_length=12, choices=Reason.choices)
    imported_from_ical = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    reopened_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(check_out__gt=F("check_in")), name="cottage_block_dates_in_order",
            ),
        ]
        indexes = [
            models.Index(fields=["cottage", "check_in"], name="cottage_block_available_idx"),
        ]


class Resource(models.Model):
    DEFAULT_CLEANING_MINUTES = 80
    DEFAULT_INSPECTION_MINUTES = 15

    class Kind(models.TextChoices):
        COTTAGE = "cottage", _("Домик")
        SAUNA = "sauna", _("Баня")
        STAFF = "staff", _("Сотрудник")
        TRANSPORT = "transport", _("Транспорт")
        EQUIPMENT = "equipment", _("Оборудование")
        OTHER = "other", _("Другой ресурс")

    organization = models.ForeignKey(Organization, on_delete=models.PROTECT)
    cottage = models.OneToOneField(Cottage, null=True, blank=True, on_delete=models.PROTECT)
    staff_member = models.OneToOneField(
        Membership, null=True, blank=True, on_delete=models.SET_NULL, related_name="staff_resource",
    )
    name = models.CharField(max_length=120)
    kind = models.CharField(max_length=12, choices=Kind.choices)
    guest_capacity = models.PositiveSmallIntegerField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    weekly_hours = models.JSONField(null=True, blank=True, default=None)
    cleaning_minutes = models.PositiveSmallIntegerField(default=DEFAULT_CLEANING_MINUTES)
    inspection_minutes = models.PositiveSmallIntegerField(default=DEFAULT_INSPECTION_MINUTES)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(Q(kind="cottage", cottage__isnull=False)
                           | (~Q(kind="cottage") & Q(cottage__isnull=True))),
                name="resource_cottage_matches_kind",
            ),
            models.CheckConstraint(
                condition=Q(guest_capacity__isnull=True) | Q(guest_capacity__gt=0),
                name="resource_positive_guest_capacity",
            ),
            models.CheckConstraint(
                condition=Q(staff_member__isnull=True) | Q(kind="staff"), name="resource_staff_link_kind",
            ),
        ]

    def __str__(self):
        return self.name


class ResourceReservation(models.Model):
    class Status(models.TextChoices):
        HELD = "held", _("Резерв")
        CONFIRMED = "confirmed", _("Подтверждено")
        CANCELLED = "cancelled", _("Отменено")
        EXPIRED = "expired", _("Истёк")

    class Source(models.TextChoices):
        BOOKING = "booking", _("Бронь")
        MANUAL_BLOCK = "manual_block", _("Закрытие дат")
        MAINTENANCE = "maintenance", _("Обслуживание")

    resource = models.ForeignKey(Resource, on_delete=models.PROTECT)
    booking = models.ForeignKey(Booking, null=True, blank=True, on_delete=models.CASCADE, related_name="resource_reservations")
    cottage_block = models.OneToOneField(CottageBlock, null=True, blank=True, on_delete=models.CASCADE)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    start_at = models.DateTimeField()
    end_at = models.DateTimeField()
    status = models.CharField(max_length=12, choices=Status.choices)
    source = models.CharField(max_length=12, choices=Source.choices)
    hold_expires_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["resource", "start_at", "end_at", "status"], name="resource_slot_lookup")]
        constraints = [
            models.CheckConstraint(condition=Q(end_at__gt=F("start_at")), name="resource_slot_order"),
            models.CheckConstraint(
                condition=~Q(status="held") | Q(hold_expires_at__isnull=False),
                name="held_resource_has_expiry",
            ),
            models.CheckConstraint(
                condition=Q(source="booking", booking__isnull=False)
                | (~Q(source="booking") & Q(booking__isnull=True)),
                name="resource_slot_source_matches_booking",
            ),
            ExclusionConstraint(
                name="resource_confirmed_slots_do_not_overlap",
                expressions=[
                    ("resource", RangeOperators.EQUAL),
                    (Func("start_at", "end_at", function="TSTZRANGE",
                          output_field=DateTimeRangeField()), RangeOperators.OVERLAPS),
                ],
                condition=Q(status="confirmed"),
            ),
        ]


class Promise(models.Model):
    class Kind(models.TextChoices):
        CLEANLINESS = "cleanliness", _("Чистота")
        HOT_WATER = "hot_water", _("Горячая вода")
        HEATING = "heating", _("Отопление")
        WIFI = "wifi", "Wi-Fi"
        SAUNA = "sauna", _("Баня")
        TRANSFER = "transfer", _("Трансфер")
        ACCESS = "access", _("Доступ в домик")
        OTHER = "other", _("Другая услуга")

    class State(models.TextChoices):
        PLANNED = "planned", _("Запланировано")
        AT_RISK = "at_risk", _("Под риском")
        READY = "ready", _("Готово")
        BLOCKED = "blocked", _("Заблокировано")
        UNAVAILABLE = "unavailable", _("Недоступно")
        FULFILLED = "fulfilled", _("Выполнено")
        WAIVED = "waived", _("Снято")

    class Verification(models.TextChoices):
        STAFF_CHECK = "staff_check", _("Проверка сотрудником")
        PHOTO = "photo", _("Фото")
        DEVICE = "device", _("Устройство")
        MANUAL = "manual", _("Ручная проверка")
        NONE = "none", _("Проверка не предусмотрена")

    booking = models.ForeignKey(Booking, on_delete=models.CASCADE, related_name="promises")
    resources = models.ManyToManyField(Resource, related_name="promises")
    title = models.CharField(max_length=120)
    kind = models.CharField(max_length=12, choices=Kind.choices)
    due_at = models.DateTimeField()
    state = models.CharField(max_length=12, choices=State.choices, default=State.PLANNED)
    required = models.BooleanField(default=True)
    verification_policy = models.CharField(max_length=12, choices=Verification.choices, default=Verification.STAFF_CHECK)
    verified_at = models.DateTimeField(null=True, blank=True)
    verified_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    verification_valid_until = models.DateTimeField(null=True, blank=True)
    version = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["booking", "state"], name="booking_promise_state_idx")]
        constraints = [models.UniqueConstraint(fields=["booking", "kind"], name="booking_promise_kind_unique")]


class Incident(models.Model):
    resource = models.ForeignKey(Resource, on_delete=models.PROTECT, related_name="outages")
    request_key = models.UUIDField(editable=False)
    description = models.CharField(max_length=500)
    reported_at = models.DateTimeField(default=timezone.now)
    expected_end = models.DateTimeField(null=True, blank=True)
    reported_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+",
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+",
    )

    class Meta:
        indexes = [
            models.Index(fields=["resource", "reported_at"], condition=Q(resolved_at__isnull=True),
                         name="open_resource_incident"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["resource", "request_key"], name="resource_incident_request"),
            models.CheckConstraint(
                condition=Q(expected_end__isnull=True) | Q(expected_end__gt=F("reported_at")),
                name="incident_end_after_report",
            ),
        ]


class IncidentImpact(models.Model):
    incident = models.ForeignKey(Incident, on_delete=models.CASCADE, related_name="impacts")
    reservation = models.ForeignKey(ResourceReservation, on_delete=models.PROTECT)
    promise = models.ForeignKey(Promise, null=True, on_delete=models.PROTECT, related_name="incident_impacts")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["incident", "reservation", "promise"], nulls_distinct=False,
                                    name="unique_incident_impact"),
        ]


class RecoveryOffer(models.Model):
    incident = models.ForeignKey(Incident, on_delete=models.CASCADE, related_name="recovery_offers")
    original = models.ForeignKey(ResourceReservation, on_delete=models.CASCADE, related_name="recovery_offers")
    target = models.ForeignKey(Resource, on_delete=models.PROTECT)
    promise = models.ForeignKey(Promise, on_delete=models.CASCADE)
    promise_version = models.PositiveIntegerField()
    start_at = models.DateTimeField()
    end_at = models.DateTimeField()
    offered_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    superseded_at = models.DateTimeField(null=True, blank=True)
    accepted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["original"], condition=Q(superseded_at__isnull=True), name="one_current_recovery_offer",
            ),
        ]


class IncidentRecovery(models.Model):
    offer = models.OneToOneField(RecoveryOffer, null=True, blank=True, on_delete=models.PROTECT, related_name="recovery")
    incident = models.ForeignKey(Incident, on_delete=models.PROTECT, related_name="recoveries")
    original = models.OneToOneField(
        ResourceReservation, on_delete=models.PROTECT, related_name="recovery_from",
    )
    replacement = models.OneToOneField(
        ResourceReservation, on_delete=models.PROTECT, related_name="recovery_to",
    )
    consent_note = models.CharField(max_length=300)
    applied_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    applied_at = models.DateTimeField(auto_now_add=True)


class BookingTermsVersion(models.Model):
    class Reason(models.TextChoices):
        BASELINE = "baseline", _("Исходные условия")
        CONFIRMED = "confirmed", _("Подтверждение брони")
        DATES = "dates", _("Перенос дат")
        REPLACEMENT = "replacement", _("Замена услуги")

    booking = models.ForeignKey(Booking, on_delete=models.CASCADE, related_name="terms_versions")
    number = models.PositiveIntegerField()
    reason = models.CharField(max_length=12, choices=Reason.choices)
    check_in = models.DateField()
    check_out = models.DateField()
    total_price = models.PositiveBigIntegerField()
    service_slots = models.JSONField(default=list)
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["booking", "number"], name="unique_booking_terms_version"),
        ]


class BookingDateChange(models.Model):
    booking = models.ForeignKey(Booking, on_delete=models.CASCADE, related_name="date_changes")
    changed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    changed_at = models.DateTimeField(auto_now_add=True)
    old_check_in = models.DateField()
    old_check_out = models.DateField()
    old_total = models.PositiveBigIntegerField()
    new_check_in = models.DateField()
    new_check_out = models.DateField()
    new_total = models.PositiveBigIntegerField()


class CleaningTask(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", _("Не назначена")
        ASSIGNED = "assigned", _("Ожидает начала")
        IN_PROGRESS = "in_progress", _("В работе")
        DONE = "done", _("Завершена")

    booking = models.OneToOneField(Booking, on_delete=models.PROTECT, related_name="cleaning_task")
    cleaner = models.ForeignKey(Membership, null=True, blank=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    done_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(done_at__isnull=True) | Q(started_at__isnull=True) | Q(done_at__gte=F("started_at")),
                name="cleaning_task_completion_after_start",
            ),
        ]

    @property
    def status(self):
        if self.done_at is not None:
            return self.Status.DONE
        if self.started_at is not None:
            return self.Status.IN_PROGRESS
        return self.Status.ASSIGNED if self.cleaner_id else self.Status.PENDING


class CleaningIncident(models.Model):
    task = models.ForeignKey(CleaningTask, on_delete=models.PROTECT, related_name="incidents")
    cleaner = models.ForeignKey(Membership, null=True, on_delete=models.SET_NULL)
    submission_key = models.UUIDField(unique=True, editable=False)
    comment = models.CharField(max_length=500)
    photo = models.BinaryField()
    created_at = models.DateTimeField(auto_now_add=True)


class Evidence(models.Model):
    class Kind(models.TextChoices):
        CHECKBOX = "checkbox", _("Чек-лист")
        PHOTO = "photo", _("Фото JPEG")

    promise = models.ForeignKey(Promise, on_delete=models.PROTECT, related_name="evidence")
    task = models.ForeignKey(CleaningTask, null=True, blank=True, on_delete=models.SET_NULL)
    promise_version = models.PositiveIntegerField()
    verification_policy = models.CharField(max_length=12, choices=Promise.Verification.choices)
    request_key = models.UUIDField(editable=False)
    kind = models.CharField(max_length=8, choices=Kind.choices)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(default=timezone.now)
    valid_until = models.DateTimeField()
    description = models.CharField(max_length=500, blank=True)
    photo = models.BinaryField(null=True)

    class Meta:
        indexes = [
            models.Index(fields=["promise", "-created_at", "-id"], name="promise_evidence_latest"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["promise", "request_key"], name="promise_evidence_request"),
            models.CheckConstraint(condition=Q(valid_until__gt=F("created_at")), name="evidence_validity_order"),
            models.CheckConstraint(condition=Q(photo__isnull=True) | Q(kind="photo"), name="evidence_photo_kind"),
        ]


class StorefrontAttempt(models.Model):
    window_start = models.DateTimeField()
    network_key = models.CharField(max_length=64)
    attempts = models.PositiveIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["window_start", "network_key"], name="unique_storefront_attempt_window"),
        ]


class ProductEvent(models.Model):
    class Name(models.TextChoices):
        HOLD_CREATED = "hold_created", _("Резервы с витрины")
        BOOKING_CONFIRMED = "booking_confirmed", _("Подтверждённые брони")
        CHECKOUT_RECORDED = "checkout_recorded", _("Оформленные выезды")
        CLEANING_COMPLETED = "cleaning_completed", _("Завершённые уборки")
        BOOKING_CANCELLED = "booking_cancelled", _("Отмены")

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


class TelegramDeliveryHeartbeat(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    last_polled_at = models.DateTimeField()

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(id=1), name="telegram_delivery_heartbeat_singleton")]


class TelegramNotice(models.Model):
    class Kind(models.TextChoices):
        HOLD_CREATED = "hold", _("Новая заявка")
        CLEANING_CREATED = "cleaning", _("Новая уборка")
        INCIDENT_OPENED = "incident", _("Сбой ресурса")

    class DeliveryError(models.TextChoices):
        API = "api", _("Ошибка Telegram")
        RATE_LIMIT = "rate_limit", _("Ограничение частоты Telegram")
        LEASE_EXPIRED = "lease_expired", _("Попытка прервана")

    booking = models.ForeignKey(Booking, null=True, on_delete=models.CASCADE)
    incident = models.ForeignKey(Incident, null=True, on_delete=models.CASCADE)
    recipient = models.ForeignKey(Membership, on_delete=models.CASCADE)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    attempts = models.PositiveIntegerField(default=0)
    cycle_start_attempts = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(default=timezone.now, null=True)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    last_attempt_at = models.DateTimeField(null=True)
    last_error = models.CharField(max_length=20, choices=DeliveryError.choices, blank=True)
    sent_at = models.DateTimeField(null=True)
    failed_at = models.DateTimeField(null=True)
    skipped_at = models.DateTimeField(null=True)

    @property
    def delivery_delay(self):
        if self.created_at is None:
            return None
        end = self.sent_at or self.failed_at or self.skipped_at or timezone.now()
        return max(0, int((end - self.created_at).total_seconds()))

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["booking", "recipient", "kind"], name="unique_telegram_notice"
            ),
            models.UniqueConstraint(fields=["incident", "recipient"], name="unique_incident_notice_recipient"),
            models.CheckConstraint(
                condition=(
                    Q(kind="incident", booking__isnull=True, incident__isnull=False)
                    | Q(kind__in=("hold", "cleaning"), booking__isnull=False, incident__isnull=True)
                ),
                name="telegram_notice_matches_subject",
            ),
        ]
