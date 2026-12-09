from django import forms
from django.core.validators import RegexValidator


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
