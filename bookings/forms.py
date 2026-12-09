from django import forms
from django.core.validators import RegexValidator

from .models import Booking, BookingPayment, Cottage, CottageBlock, Resource
from .promises import Slot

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


class ResourceBookingForm(BookingForm):
    guest_count = forms.IntegerField(label="Число гостей", min_value=1, max_value=32767, required=False)
    service_resource = forms.ModelChoiceField(queryset=Resource.objects.none(), label="Дополнительная услуга", required=False)
    service_start = forms.DateTimeField(label="Начало услуги", required=False,
        widget=forms.DateTimeInput(format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"}))
    service_end = forms.DateTimeField(label="Конец услуги", required=False,
        widget=forms.DateTimeInput(format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"}))

    def __init__(self, *args, resources=None, **kwargs):
        super().__init__(*args, **kwargs)
        if resources is None:
            self.fields.pop("guest_count")
        if resources is None or not resources.exists():
            for name in ("service_resource", "service_start", "service_end"):
                self.fields.pop(name)
        else:
            self.fields["service_resource"].queryset = resources.order_by("kind", "name", "pk")

    def clean(self):
        data = super().clean()
        resource = data.pop("service_resource", None)
        start = data.pop("service_start", None)
        end = data.pop("service_end", None)
        data["services"] = ()
        if any((resource, start, end)) and not all((resource, start, end)):
            raise forms.ValidationError("Для услуги укажите ресурс, начало и конец.")
        if resource:
            data["services"] = (Slot(resource, start, end),)
        return data


class ManualBookingForm(ResourceBookingForm):
    cottage = forms.ModelChoiceField(queryset=Cottage.objects.none(), label="Домик")
    source = forms.ChoiceField(
        label="Источник",
        choices=(
            (Booking.Source.PHONE, Booking.Source.PHONE.label),
            (Booking.Source.WHATSAPP, Booking.Source.WHATSAPP.label),
            (Booking.Source.INSTAGRAM, Booking.Source.INSTAGRAM.label),
            (Booking.Source.OTHER, Booking.Source.OTHER.label),
        ),
    )
    prepayment_amount = forms.IntegerField(
        label="Полученная предоплата, сом", min_value=1, max_value=2**63 - 1, required=False,
    )
    cleaning_start = forms.DateTimeField(
        label="Плановое начало уборки", required=False,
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
        fields = ["name", "guest_capacity", "is_active", "cleaning_minutes", "inspection_minutes"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["name"].label = "Название"
        self.fields["guest_capacity"].label = "Вместимость гостей"
        self.fields["is_active"].label = "Доступен"
        self.fields["cleaning_minutes"].label = "Уборка, минут"
        self.fields["inspection_minutes"].label = "Проверка, минут"
        if self.instance.kind != Resource.Kind.COTTAGE:
            self.fields.pop("cleaning_minutes")
            self.fields.pop("inspection_minutes")


class DateChangeForm(forms.Form):
    check_in = BookingForm.base_fields["check_in"]
    check_out = BookingForm.base_fields["check_out"]


class CottageBlockForm(DateChangeForm):
    cottage = forms.ModelChoiceField(queryset=Cottage.objects.none(), label="Домик")
    reason = forms.ChoiceField(choices=CottageBlock.Reason.choices, label="Причина")
    field_order = ["cottage", "check_in", "check_out", "reason"]

    def __init__(self, *args, cottages, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["cottage"].queryset = cottages.order_by("name", "pk")
        self.fields["check_in"].label = "Закрыть с"
        self.fields["check_out"].label = "Открыть с"


class BookingPaymentForm(forms.Form):
    amount = forms.IntegerField(label="Сумма, сом", min_value=1, max_value=2**63 - 1)
    method = forms.ChoiceField(label="Способ оплаты", choices=BookingPayment.Method.choices)
    request_key = forms.UUIDField(widget=forms.HiddenInput())
