from django import forms
from django.core.validators import RegexValidator
from django.utils import timezone

from .models import Booking, BookingDepositMovement, BookingPayment, Cottage, CottageBlock, Organization

class BookingForm(forms.Form):
    check_in = forms.DateField(
        label="Заезд",
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    check_out = forms.DateField(
        label="Выезд",
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    guest_name = forms.CharField(
        label="Имя",
        max_length=100,
        widget=forms.TextInput(attrs={"autocomplete": "name"}),
    )
    guest_phone = forms.CharField(
        label="Телефон для связи",
        max_length=25,
        widget=forms.TextInput(attrs={"type": "tel", "autocomplete": "tel"}),
        validators=[
            RegexValidator(
                r"^\+?[0-9() -]+\Z",
                "Укажите номер телефона с цифрами и кодом страны при необходимости.",
            ),
        ],
    )
    request_key = forms.UUIDField(widget=forms.HiddenInput())

    def clean_guest_phone(self):
        value = self.cleaned_data["guest_phone"]
        digits = "".join(character for character in value if character.isdigit())
        if not 7 <= len(digits) <= 15:
            raise forms.ValidationError("В номере телефона должно быть от 7 до 15 цифр.")
        return f"+{digits}" if value.startswith("+") else digits

    def clean(self):
        data = super().clean()
        check_in = data.get("check_in")
        check_out = data.get("check_out")
        if check_in and check_out and check_out <= check_in:
            self.add_error("check_out", "Дата выезда должна быть позже даты заезда.")
        return data


class StorefrontBookingForm(BookingForm):
    source = forms.CharField(required=False, widget=forms.HiddenInput())

    tagged_sources = (Booking.Source.INSTAGRAM, Booking.Source.WHATSAPP, Booking.Source.PARTNER)

    @classmethod
    def normalize_source(cls, value):
        value = value.strip().lower()
        return value if value in cls.tagged_sources else Booking.Source.STOREFRONT

    def clean_source(self):
        return self.normalize_source(self.cleaned_data["source"])


class ManualBookingForm(BookingForm):
    cottage = forms.ModelChoiceField(queryset=Cottage.objects.none(), label="Домик")
    source = forms.ChoiceField(
        label="Источник",
        choices=(
            (Booking.Source.PHONE, Booking.Source.PHONE.label),
            (Booking.Source.WHATSAPP, Booking.Source.WHATSAPP.label),
            (Booking.Source.INSTAGRAM, Booking.Source.INSTAGRAM.label),
            (Booking.Source.PARTNER, Booking.Source.PARTNER.label),
            (Booking.Source.OTHER, Booking.Source.OTHER.label),
        ),
    )
    prepayment_amount = forms.IntegerField(
        label="Полученная предоплата, сом", min_value=1, max_value=2**63 - 1, required=False,
    )
    field_order = ["cottage", "source", "check_in", "check_out", "guest_name", "guest_phone", "prepayment_amount"]

    def __init__(self, *args, cottages, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["cottage"].queryset = cottages.order_by("name", "pk")


class DateChangeForm(forms.Form):
    check_in = BookingForm.base_fields["check_in"]
    check_out = BookingForm.base_fields["check_out"]


class CottageSettingsForm(forms.ModelForm):
    class Meta:
        model = Cottage
        fields = ["weekday_price", "weekend_price", "is_published"]
        labels = {
            "weekday_price": "Воскресенье–четверг, сом за ночь",
            "weekend_price": "Пятница и суббота, сом за ночь",
            "is_published": "Открыть витрину для новых заявок",
        }


class CottageCreateForm(CottageSettingsForm):
    organization = forms.ModelChoiceField(queryset=Organization.objects.none(), label="Организация")
    request_key = forms.UUIDField(widget=forms.HiddenInput())

    class Meta(CottageSettingsForm.Meta):
        fields = ["organization", "name", "location", "description", "weekday_price", "weekend_price"]
        labels = {
            **CottageSettingsForm.Meta.labels,
            "name": "Название объекта",
            "location": "Местоположение",
            "description": "Описание для гостей",
        }
        widgets = {"description": forms.Textarea(attrs={"rows": 4})}

    def __init__(self, *args, organizations, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["organization"].queryset = organizations


class CottageBlockForm(DateChangeForm):
    cottage = forms.ModelChoiceField(queryset=Cottage.objects.none(), label="Домик")
    reason = forms.ChoiceField(choices=CottageBlock.Reason.choices, label="Причина")
    field_order = ["cottage", "check_in", "check_out", "reason"]

    def __init__(self, *args, cottages, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["cottage"].queryset = cottages.order_by("name", "pk")
        self.fields["check_in"].label = "Закрыть с"
        self.fields["check_out"].label = "Открыть с"


class LateTransferForm(forms.Form):
    amount = forms.IntegerField(label="Сумма перевода, сом", min_value=1, max_value=2**63 - 1)
    reason = forms.CharField(label="Причина позднего зачисления", max_length=250)


class ReportPeriodForm(forms.Form):
    date_from = forms.DateField(
        label="С даты", required=False, input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    date_to = forms.DateField(
        label="По дату включительно", required=False, input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )

    def clean(self):
        data = super().clean()
        if self.errors:
            return data
        start, end = data["date_from"], data["date_to"]
        if (start is None) != (end is None):
            raise forms.ValidationError("Укажите обе даты периода.")
        if start and (start > end or end > timezone.localdate()):
            raise forms.ValidationError("Проверьте порядок дат. Конец периода — сегодня или раньше.")
        return data


class DepositMovementForm(forms.Form):
    kind = forms.ChoiceField(label="Операция", choices=BookingDepositMovement.Kind.choices)
    amount = forms.IntegerField(label="Сумма, сом", min_value=1, max_value=2**63 - 1)
    note = forms.CharField(
        label="Комментарий", required=False, max_length=250,
        help_text="Для удержания укажите причину.",
    )
    request_key = forms.UUIDField(widget=forms.HiddenInput())

    def clean(self):
        data = super().clean()
        if data.get("kind") == BookingDepositMovement.Kind.RETAINED and not data.get("note"):
            self.add_error("note", "Укажите причину удержания.")
        return data


class BookingPaymentForm(forms.Form):
    amount = forms.IntegerField(label="Сумма, сом", min_value=1, max_value=2**63 - 1)
    method = forms.ChoiceField(label="Способ оплаты", choices=BookingPayment.Method.choices)
    request_key = forms.UUIDField(widget=forms.HiddenInput())
