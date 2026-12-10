from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db import transaction
from django.http import Http404
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _

from .dashboard import owned_cottages, owner_memberships
from .forms import CottageSettingsForm
from .models import Cottage, CottageRateChange


PREVIEW_SALT = "bookings.bulk-pricing"
PREVIEW_SECONDS = 15 * 60
MAX_COTTAGES = 50
PRICE_FIELDS = ("weekday_price", "weekend_price")


class CottageChoices(forms.ModelMultipleChoiceField):
    def label_from_instance(self, cottage):
        return f"{cottage.name} · {cottage.organization.name}"


class BulkPricingForm(forms.ModelForm):
    cottages = CottageChoices(
        queryset=Cottage.objects.none(), label=_("Домики"), widget=forms.CheckboxSelectMultiple,
        help_text=format_lazy(_("Выберите от 2 до {limit} домиков."), limit=MAX_COTTAGES),
    )

    class Meta:
        model = Cottage
        fields = ["cottages", *PRICE_FIELDS]
        labels = CottageSettingsForm.Meta.labels

    def __init__(self, *args, cottages, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["cottages"].queryset = cottages
        for field in PRICE_FIELDS:
            self.fields[field].required = False

    def clean_cottages(self):
        selected = list(self.cleaned_data["cottages"])
        if not 2 <= len(selected) <= MAX_COTTAGES:
            raise forms.ValidationError(_("Выберите от 2 до {limit} домиков.").format(limit=MAX_COTTAGES))
        return selected

    def clean(self):
        values = super().clean()
        if not self.errors and all(values.get(field) is None for field in PRICE_FIELDS):
            raise forms.ValidationError(_("Укажите хотя бы один тариф."))
        return values


class StaleRates(ValueError):
    pass


def cottage_prices(cottage):
    return [cottage.weekday_price, cottage.weekend_price]


def updated_prices(previous_prices, overrides):
    return [new if new is not None else previous for new, previous in zip(overrides, previous_prices)]


@transaction.atomic
def apply_rates(user, snapshots, prices):
    cottages = list(owned_cottages(user).filter(pk__in=snapshots).order_by("pk").select_for_update(of=("self",)))
    if len(cottages) != len(snapshots):
        raise Http404
    organizations = {cottage.organization_id for cottage in cottages}
    locked_memberships = owner_memberships(user).filter(organization_id__in=organizations).order_by("pk")
    if set(locked_memberships.select_for_update(of=("self",)).values_list("organization_id", flat=True)) != organizations:
        raise Http404

    current = [cottage_prices(cottage) for cottage in cottages]
    before = [snapshots[str(cottage.pk)] for cottage in cottages]
    after = [updated_prices(previous_prices, prices) for previous_prices in before]
    if current == after:
        return False
    if current != before:
        raise StaleRates

    changed = []
    history = []
    for cottage, old, new in zip(cottages, before, after):
        if old != new:
            cottage.weekday_price, cottage.weekend_price = new
            changed.append(cottage)
            history.append(CottageRateChange.from_cottage(cottage, user, old))
    Cottage.objects.bulk_update(changed, PRICE_FIELDS)
    CottageRateChange.objects.bulk_create(history)
    return True


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def bulk_pricing(request):
    if not owner_memberships(request.user).exists():
        raise Http404
    cottages = owned_cottages(request.user).select_related("organization").order_by("organization__name", "name", "pk")
    action = request.POST.get("action")
    form = BulkPricingForm(request.POST if action == "preview" else None, cottages=cottages, label_suffix="")
    token = ""
    rows = []
    issue = ""
    status = 200
    if request.method == "POST":
        if action == "preview" and form.is_valid():
            selected = form.cleaned_data["cottages"]
            prices = [form.cleaned_data[field] for field in PRICE_FIELDS]
            snapshots = {str(cottage.pk): cottage_prices(cottage) for cottage in selected}
            token = signing.dumps(
                {"user": request.user.pk, "snapshots": snapshots, "prices": prices}, salt=PREVIEW_SALT, compress=True,
            )
            rows = [(cottage, updated_prices(cottage_prices(cottage), prices)) for cottage in selected]
        elif action == "preview":
            status = 400
        elif action == "apply":
            try:
                token_value = request.POST.get("preview", "")
                if len(token_value) > 10_000:
                    raise signing.BadSignature
                preview = signing.loads(token_value, salt=PREVIEW_SALT, max_age=PREVIEW_SECONDS)
                if preview["user"] != request.user.pk:
                    raise signing.BadSignature
                changed = apply_rates(request.user, preview["snapshots"], preview["prices"])
            except signing.BadSignature:
                issue = _("Предпросмотр недоступен. Выберите домики и проверьте тарифы ещё раз.")
                status = 409
            except StaleRates:
                form = BulkPricingForm(
                    cottages=cottages, label_suffix="",
                    initial={"cottages": list(preview["snapshots"]), **dict(zip(PRICE_FIELDS, preview["prices"]))},
                )
                issue = _("Тарифы изменились после предпросмотра. Проверьте текущие цены и подтвердите ещё раз.")
                status = 409
            else:
                messages.success(request, _("Тарифы обновлены.") if changed else _("Тарифы уже актуальны."))
                return redirect("owner_setup")
        else:
            raise Http404
    return render(request, "bookings/owner_bulk_pricing.html", {
        "form": form, "preview": token, "rows": rows, "issue": issue,
    }, status=status)
