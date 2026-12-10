import uuid
from datetime import datetime

from django import forms
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.paginator import Paginator
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe
from django.utils.translation import gettext_lazy as _

from .models import Booking, Incident, Membership, Promise, RecoveryOffer, Resource, ResourceReservation
from .passport import passport_link
from .promise_views import resource_scope
from .resource_incidents import (
    apply_outage_replacement, outage_replacements, owner_incidents, report_outage, resolve_outage,
)
from .recovery_offers import apply_accepted_offer, available_offers, publish_offer
from .services import BookingRejected


class OutageForm(forms.Form):
    request_key = forms.UUIDField(widget=forms.HiddenInput())
    resource = forms.ModelChoiceField(queryset=Resource.objects.none(), label=_("Ресурс"))
    description = forms.CharField(max_length=500, label=_("Что произошло"), widget=forms.Textarea)
    expected_end = forms.DateTimeField(
        label=_("Ожидаемое восстановление по Бишкеку"), required=False,
        widget=forms.DateTimeInput(attrs={"type": "datetime-local"}),
        help_text=_("Если срок неизвестен, ресурс будет закрыт до устранения инцидента."),
    )

    def __init__(self, *args, resources, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["resource"].queryset = resources.order_by("name", "pk")


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def incidents(request):
    scope = resource_scope(request.user)
    form = OutageForm(
        request.POST if request.method == "POST" else None, resources=scope, label_suffix="",
        initial={"request_key": uuid.uuid4(), "resource": request.GET.get("resource")},
    )
    status = 200
    if request.method == "POST":
        status = 400
        if form.is_valid():
            data = form.cleaned_data.copy()
            resource = data.pop("resource")
            try:
                incident = report_outage(scope, resource.pk, actor_id=request.user.pk, **data)
            except Resource.DoesNotExist as error:
                raise Http404 from error
            except BookingRejected as error:
                form.add_error(None, str(error))
                status = 409
            else:
                return redirect("owner_incident", incident_id=incident.pk)
    rows = owner_incidents(request.user.pk).select_related("resource").order_by("-reported_at", "-pk")
    return render(request, "bookings/owner_incidents.html", {
        "form": form, "page": Paginator(rows, 20).get_page(request.GET.get("page")),
    }, status=status)


@never_cache
@login_required
@require_safe
def detail(request, incident_id):
    resource_scope(request.user)
    if not 0 < incident_id <= 2**63 - 1:
        raise Http404
    incident = get_object_or_404(
        owner_incidents(request.user.pk).select_related("resource", "reported_by", "resolved_by"), pk=incident_id,
    )
    impacts = incident.impacts.select_related(
        "reservation__booking__cottage", "reservation__recovery_from__replacement__resource",
        "reservation__recovery_from__applied_by", "reservation__recovery_from__offer", "promise",
    ).order_by("reservation__booking_id", "reservation__start_at", "promise_id", "pk")
    return render(request, "bookings/owner_incident.html", {
        "incident": incident, "page": Paginator(impacts, 40).get_page(request.GET.get("page")),
    })


RECOVERY_SALT = "bookings.incident-replacement"


class SlotSelectionForm(forms.Form):
    choice = forms.CharField(max_length=500, widget=forms.HiddenInput())


class RecoveryForm(SlotSelectionForm):
    consent_note = forms.CharField(
        label=_("Как получено согласие гостя"), max_length=300, widget=forms.Textarea(attrs={"rows": 3}),
    )
    approved = forms.BooleanField(label=_("Гость согласился на указанные ресурс и время"))


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def recover(request, incident_id, reservation_id):
    resource_scope(request.user)
    if not (0 < incident_id <= 2**63 - 1 and 0 < reservation_id <= 2**63 - 1):
        raise Http404
    incident = get_object_or_404(
        owner_incidents(request.user.pk).select_related("resource"), pk=incident_id,
    )
    original = get_object_or_404(
        ResourceReservation.objects.select_related("resource", "booking__cottage"),
        pk=reservation_id, pk__in=incident.impacts.values("reservation_id"),
        booking__cottage__organization_id=incident.resource.organization_id,
    )
    action = request.POST.get("action") if request.method == "POST" else None
    data = request.POST if request.method == "POST" else None
    form = RecoveryForm(data if action not in ("propose", "apply_offer") else None, label_suffix="")
    selection = SlotSelectionForm(data)
    error_message = ""
    status = 200
    if request.method == "POST":
        status = 400
        try:
            if action == "apply_offer":
                offer_id = int(request.POST.get("offer_id", ""))
                if not 0 < offer_id <= 2**63 - 1:
                    raise ValueError
                apply_accepted_offer(request.user.pk, incident_id, original, offer_id)
                return redirect("owner_incident", incident_id=incident_id)
            if action == "propose" and not passport_link(request, original.booking):
                raise BookingRejected(_("Для этой брони гостевой паспорт недоступен."))
            submitted = selection if action == "propose" else form
            if submitted.is_valid():
                incident_key, reservation_key, resource_id, start, end = signing.loads(
                    submitted.cleaned_data["choice"], salt=RECOVERY_SALT, max_age=1800,
                )
                if (incident_key, reservation_key) != (incident_id, reservation_id):
                    raise signing.BadSignature
                slot = {"resource_id": resource_id, "start": datetime.fromisoformat(start), "end": datetime.fromisoformat(end)}
                if action == "propose":
                    publish_offer(request.user.pk, incident_id, original, **slot)
                    return redirect("owner_recover_incident", incident_id=incident_id, reservation_id=reservation_id)
                apply_outage_replacement(
                    request.user.pk, incident_id, reservation_id, **slot, consent_note=form.cleaned_data["consent_note"],
                )
                return redirect("owner_incident", incident_id=incident_id)
            if action == "propose":
                error_message = _("Выберите слот, который хотите предложить гостю.")
        except (signing.BadSignature, TypeError, ValueError):
            error_message = _("Откройте список вариантов заново и выберите замену.")
        except (Incident.DoesNotExist, ResourceReservation.DoesNotExist, Booking.DoesNotExist,
                Membership.DoesNotExist, RecoveryOffer.DoesNotExist) as error:
            raise Http404 from error
        except Promise.DoesNotExist:
            error_message = _("Услуга изменилась. Откройте карточку брони.")
            status = 409
        except BookingRejected as error:
            error_message = str(error)
            status = 409
    options = [
        (slot, signing.dumps(
            [incident_id, reservation_id, slot.resource.pk, slot.start_at.isoformat(), slot.end_at.isoformat()],
            salt=RECOVERY_SALT,
        ))
        for slot in outage_replacements(incident, original, timezone.now())
    ]
    now = timezone.now()
    offer_history = RecoveryOffer.objects.filter(incident=incident, original=original).select_related(
        "target", "recovery",
    ).order_by("-pk")
    return render(request, "bookings/owner_incident_recovery.html", {
        "incident": incident, "original": original, "options": options, "form": form, "error_message": error_message,
        "passport_url": passport_link(request, original.booking),
        "current_offer": available_offers(offer_history, now).first(),
        "offer_history": offer_history[:10],
    }, status=status)


@never_cache
@login_required
@require_POST
def resolve(request, incident_id):
    scope = resource_scope(request.user)
    if not 0 < incident_id <= 2**63 - 1:
        raise Http404
    try:
        resolve_outage(scope, incident_id, actor_id=request.user.pk)
    except (Incident.DoesNotExist, Resource.DoesNotExist) as error:
        raise Http404 from error
    return redirect("owner_incident", incident_id=incident_id)
