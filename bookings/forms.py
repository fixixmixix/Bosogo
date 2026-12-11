from django import forms
from django.core.validators import RegexValidator
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from .models import Booking, BookingDepositMovement, BookingPayment, Cottage, CottageBlock, Membership, Organization, Resource
from .promises import Slot

class BookingForm(forms.Form):
    check_in = forms.DateField(
        label=_("Заезд"),
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    check_out = forms.DateField(
        label=_("Выезд"),
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    guest_name = forms.CharField(
        label=_("Имя"),
        max_length=100,
        widget=forms.TextInput(attrs={"autocomplete": "name"}),
    )
    guest_phone = forms.CharField(
        label=_("Телефон для связи"),
        max_length=25,
        widget=forms.TextInput(attrs={"type": "tel", "autocomplete": "tel"}),
        validators=[
            RegexValidator(
                r"^\+?[0-9() -]+\Z",
                _("Укажите номер телефона с цифрами и кодом страны при необходимости."),
            ),
        ],
    )
    request_key = forms.UUIDField(widget=forms.HiddenInput())

    def clean_guest_phone(self):
        value = self.cleaned_data["guest_phone"]
        digits = "".join(character for character in value if character.isdigit())
        if not 7 <= len(digits) <= 15:
            raise forms.ValidationError(_("В номере телефона должно быть от 7 до 15 цифр."))
        return f"+{digits}" if value.startswith("+") else digits

    def clean(self):
        data = super().clean()
        check_in = data.get("check_in")
        check_out = data.get("check_out")
        if check_in and check_out and check_out <= check_in:
            self.add_error("check_out", _("Дата выезда должна быть позже даты заезда."))
        return data


class ServiceResourceField(forms.ModelChoiceField):
    def label_from_instance(self, resource):
        from .templatetags.guest_text import DEMO_SAUNA

        # The kind already says "sauna", so the demo's "Демо-баня S1" is shown as "Баня · S1".
        return f"{resource.get_kind_display()} · {resource.name.removeprefix(DEMO_SAUNA)}"


class ResourceBookingForm(BookingForm):
    guest_count = forms.IntegerField(label=_("Число гостей"), min_value=1, max_value=32767, required=False)
    SERVICE_FIELDS = (
        ("service", (_("Дополнительная услуга"), _("Начало услуги"), _("Конец услуги"))),
        ("second_service", (_("Вторая услуга"), _("Начало второй услуги"), _("Конец второй услуги"))),
    )

    def __init__(self, *args, resources=None, **kwargs):
        super().__init__(*args, **kwargs)
        if resources is None:
            self.fields.pop("guest_count")
            resources = Resource.objects.none()
        kinds = set(resources.order_by().values_list("kind", flat=True).distinct())
        for index, (prefix, labels) in enumerate(self.SERVICE_FIELDS):
            submitted = self.is_bound and any(
                self.data.get(self.add_prefix(f"{prefix}_{suffix}")) for suffix in ("resource", "start", "end")
            )
            if index >= len(kinds) and not submitted:
                continue
            self.fields[f"{prefix}_resource"] = ServiceResourceField(
                queryset=resources.order_by("kind", "name", "pk"), label=labels[0], required=False,
                empty_label=_("Без услуги"),
            )
            for suffix, label in zip(("start", "end"), labels[1:]):
                self.fields[f"{prefix}_{suffix}"] = forms.DateTimeField(
                    label=label, required=False,
                    widget=forms.DateTimeInput(format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"}),
                )

    def clean(self):
        data = super().clean()
        services = []
        for prefix, _labels in self.SERVICE_FIELDS:
            names = tuple(f"{prefix}_{suffix}" for suffix in ("resource", "start", "end"))
            resource, start, end = (data.pop(name, None) for name in names)
            if any(name in self.errors for name in names) or not any((resource, start, end)):
                continue
            if not all((resource, start, end)):
                self.add_error(None, _("Для каждой выбранной услуги укажите ресурс, начало и конец."))
            elif any(slot.resource.kind == resource.kind for slot in services):
                self.add_error(names[0], _("Выберите услугу другого типа. Можно добавить одну баню и один трансфер."))
            else:
                services.append(Slot(resource, start, end))
        data["services"] = tuple(services)
        return data


class StorefrontBookingForm(ResourceBookingForm):
    source = forms.CharField(required=False, widget=forms.HiddenInput())

    tagged_sources = (Booking.Source.INSTAGRAM, Booking.Source.WHATSAPP, Booking.Source.PARTNER)

    @classmethod
    def normalize_source(cls, value):
        value = value.strip().lower()
        return value if value in cls.tagged_sources else Booking.Source.STOREFRONT

    def clean_source(self):
        return self.normalize_source(self.cleaned_data["source"])


class ManualBookingForm(ResourceBookingForm):
    cottage = forms.ModelChoiceField(queryset=Cottage.objects.none(), label=_("Домик"))
    source = forms.ChoiceField(
        label=_("Источник"),
        choices=(
            (Booking.Source.PHONE, Booking.Source.PHONE.label),
            (Booking.Source.WHATSAPP, Booking.Source.WHATSAPP.label),
            (Booking.Source.INSTAGRAM, Booking.Source.INSTAGRAM.label),
            (Booking.Source.PARTNER, Booking.Source.PARTNER.label),
            (Booking.Source.OTHER, Booking.Source.OTHER.label),
        ),
    )
    prepayment_amount = forms.IntegerField(
        label=_("Полученная предоплата, сом"), min_value=1, max_value=2**63 - 1, required=False,
    )
    cleaning_start = forms.DateTimeField(
        label=_("Плановое начало уборки"), required=False,
        widget=forms.DateTimeInput(format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"}),
    )
    field_order = ["cottage", "source", "check_in", "check_out", "guest_name", "guest_phone", "prepayment_amount"]

    def __init__(self, *args, cottages, **kwargs):
        resources = kwargs.get("resources")
        super().__init__(*args, **kwargs)
        self.fields["cottage"].queryset = cottages.order_by("name", "pk")
        if resources is None:
            self.fields.pop("cleaning_start")


class ResourceSettingsForm(forms.ModelForm):
    class Meta:
        model = Resource
        fields = ["name", "guest_capacity", "is_active", "cleaning_minutes", "inspection_minutes", "staff_member"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["name"].label = _("Название")
        self.fields["guest_capacity"].label = _("Вместимость гостей")
        self.fields["is_active"].label = _("Доступен")
        self.fields["cleaning_minutes"].label = _("Уборка, минут")
        self.fields["inspection_minutes"].label = _("Проверка, минут")
        if self.instance.kind == Resource.Kind.STAFF:
            self.fields["staff_member"].label = _("Смотритель")
            self.fields["staff_member"].queryset = Membership.objects.filter(
                organization_id=self.instance.organization_id, role=Membership.Role.CLEANER, user__is_active=True,
            ).select_related("user").order_by("user__username", "pk")
        else:
            self.fields.pop("staff_member")
        if self.instance.kind != Resource.Kind.COTTAGE:
            self.fields.pop("cleaning_minutes")
            self.fields.pop("inspection_minutes")


class DateChangeForm(forms.Form):
    check_in = BookingForm.base_fields["check_in"]
    check_out = BookingForm.base_fields["check_out"]


class CottageSettingsForm(forms.ModelForm):
    requested_prepayment_amount = forms.IntegerField(
        label=_("Сумма предоплаты, сом"), required=False, min_value=1, max_value=2**63 - 1,
        help_text=_("Для новых резервов. Если проживание стоит меньше, предоплата равна стоимости. Оставьте поле пустым, чтобы согласовывать сумму с гостем."),
    )
    class Meta:
        model = Cottage
        fields = [
            "weekday_price", "weekend_price", "is_published", "requested_prepayment_amount", "prepayment_instructions",
            "contact_phone",
        ]
        labels = {
            "weekday_price": _("Воскресенье–четверг, сом за ночь"),
            "weekend_price": _("Пятница и суббота, сом за ночь"),
            "is_published": _("Открыть витрину для новых заявок"),
            "prepayment_instructions": _("Инструкция по предоплате для гостя"),
            "contact_phone": _("Телефон для гостей"),
        }
        widgets = {
            "prepayment_instructions": forms.Textarea(attrs={"rows": 4}),
            "contact_phone": forms.TextInput(attrs={"type": "tel", "autocomplete": "tel", "inputmode": "tel", "placeholder": "+996 555 123 456"}),
        }
        help_texts = {
            "prepayment_instructions": _(
                "Укажите способ перевода или контакты для связи. "
                "Текст показывается гостю по ссылке активного резерва. Изменения действуют на новые заявки."
            ),
            "contact_phone": _(
                "Гость увидит кнопки «Позвонить» и «WhatsApp» на странице своей заявки, пока резерв действует или бронь подтверждена."
            ),
        }

    def clean_requested_prepayment_amount(self):
        if self.add_prefix("requested_prepayment_amount") not in self.data:
            return self.instance.requested_prepayment_amount
        return self.cleaned_data["requested_prepayment_amount"]

    def clean_contact_phone(self):
        if self.add_prefix("contact_phone") not in self.data:
            return self.instance.contact_phone
        phone = " ".join(self.cleaned_data["contact_phone"].split())
        digits = "".join(ch for ch in phone if ch.isdigit())
        if phone and (not 9 <= len(digits) <= 15 or any(ch not in "+0123456789 ()-" for ch in phone)):
            raise forms.ValidationError(_("Укажите номер телефона, например +996 555 123 456."))
        return phone

    def clean_prepayment_instructions(self):
        if self.add_prefix("prepayment_instructions") not in self.data:
            return self.instance.prepayment_instructions
        return self.cleaned_data["prepayment_instructions"]


class CottageCleanerChoice(forms.ModelChoiceField):
    def label_from_instance(self, member):
        return member.user.get_username()


class CottageCleanerForm(forms.Form):
    cleaner = CottageCleanerChoice(
        queryset=Membership.objects.none(), required=False, label=_("Смотритель"), empty_label=_("Без смотрителя"),
    )

    def __init__(self, *args, cottage, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial["cleaner"] = cottage.cleaner_id
        self.fields["cleaner"].queryset = Membership.objects.filter(
            organization_id=cottage.organization_id, role=Membership.Role.CLEANER, user__is_active=True,
        ).select_related("user").order_by("user__username", "pk")


class CottageWeatherForm(forms.ModelForm):
    class Meta:
        model = Cottage
        fields = ["weather_latitude", "weather_longitude"]
        labels = {"weather_latitude": _("Широта"), "weather_longitude": _("Долгота")}

    def clean(self):
        data = super().clean()
        if not self.errors and (data["weather_latitude"] is None) != (data["weather_longitude"] is None):
            raise forms.ValidationError(_("Укажите обе координаты или очистите оба поля."))
        return data


class CottageCreateForm(CottageSettingsForm):
    organization = forms.ModelChoiceField(queryset=Organization.objects.none(), label=_("Организация"))
    request_key = forms.UUIDField(widget=forms.HiddenInput())

    class Meta(CottageSettingsForm.Meta):
        fields = ["organization", "name", "location", "description", "weekday_price", "weekend_price"]
        labels = {
            **CottageSettingsForm.Meta.labels,
            "name": _("Название объекта"),
            "location": _("Местоположение"),
            "description": _("Описание для гостей"),
        }
        widgets = {"description": forms.Textarea(attrs={"rows": 4})}

    def __init__(self, *args, organizations, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["organization"].queryset = organizations


class CottageBlockForm(DateChangeForm):
    cottage = forms.ModelChoiceField(queryset=Cottage.objects.none(), label=_("Домик"))
    reason = forms.ChoiceField(choices=CottageBlock.Reason.choices, label=_("Причина"))
    field_order = ["cottage", "check_in", "check_out", "reason"]

    def __init__(self, *args, cottages, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["cottage"].queryset = cottages.order_by("name", "pk")
        self.fields["check_in"].label = _("Закрыть с")
        self.fields["check_out"].label = _("Открыть с")


class LateTransferForm(forms.Form):
    amount = forms.IntegerField(label=_("Сумма перевода, сом"), min_value=1, max_value=2**63 - 1)
    reason = forms.CharField(label=_("Причина позднего зачисления"), max_length=250)


class ReportPeriodForm(forms.Form):
    date_from = forms.DateField(
        label=_("С даты"), required=False, input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    date_to = forms.DateField(
        label=_("По дату включительно"), required=False, input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )

    def clean(self):
        data = super().clean()
        if self.errors:
            return data
        start, end = data["date_from"], data["date_to"]
        if (start is None) != (end is None):
            raise forms.ValidationError(_("Укажите обе даты периода."))
        if start and (start > end or end > timezone.localdate()):
            raise forms.ValidationError(_("Проверьте порядок дат. Конец периода — сегодня или раньше."))
        return data


class DepositMovementForm(forms.Form):
    kind = forms.ChoiceField(label=_("Операция"), choices=BookingDepositMovement.Kind.choices)
    amount = forms.IntegerField(label=_("Сумма, сом"), min_value=1, max_value=2**63 - 1)
    note = forms.CharField(
        label=_("Комментарий"), required=False, max_length=250,
        help_text=_("Для удержания укажите причину."),
    )
    request_key = forms.UUIDField(widget=forms.HiddenInput())

    def clean(self):
        data = super().clean()
        if data.get("kind") == BookingDepositMovement.Kind.RETAINED and not data.get("note"):
            self.add_error("note", _("Укажите причину удержания."))
        return data


class BookingPaymentForm(forms.Form):
    amount = forms.IntegerField(label=_("Сумма, сом"), min_value=1, max_value=2**63 - 1)
    method = forms.ChoiceField(label=_("Способ оплаты"), choices=BookingPayment.Method.choices)
    request_key = forms.UUIDField(widget=forms.HiddenInput())


class BookingRefundForm(BookingPaymentForm):
    note = forms.CharField(label=_("Причина возврата"), max_length=250)
