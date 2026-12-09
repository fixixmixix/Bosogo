from datetime import timedelta

from django import forms
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from .dashboard import owned_cottages, owner_memberships
from .forms import ResourceSettingsForm
from .models import Organization, Promise, Resource, ResourceReservation
from .promises import Slot, active_slots, alternative_slots, local_time, schedule_maintenance
from .services import BookingRejected, managed_bookings


def resource_scope(user):
    owners = owner_memberships(user)
    if not settings.BOSOGO_PROMISE_ENGINE_ENABLED or not owners.exists():
        raise Http404
    return Resource.objects.filter(organization_id__in=owners.values("organization_id"))


class AddResourceForm(forms.Form):
    organization = forms.ModelChoiceField(queryset=Organization.objects.none(), label="Организация")
    name = forms.CharField(max_length=120, label="Название")
    kind = forms.ChoiceField(choices=Resource.Kind.choices[1:], label="Тип")


class MaintenanceForm(forms.Form):
    start_at = forms.DateTimeField(label="Закрыть с", widget=forms.DateTimeInput(attrs={"type": "datetime-local"}))
    end_at = forms.DateTimeField(label="Открыть с", widget=forms.DateTimeInput(attrs={"type": "datetime-local"}))


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def resources(request):
    scope = resource_scope(request.user)
    form = AddResourceForm(request.POST if request.method == "POST" else None, label_suffix="")
    form.fields["organization"].queryset = Organization.objects.filter(
        pk__in=owner_memberships(request.user).values("organization_id"),
    )
    if request.method == "POST" and form.is_valid():
        resource = scope.create(**form.cleaned_data)
        return redirect("owner_resource_edit", resource_id=resource.pk)
    return render(request, "bookings/owner_resources.html", {
        "resources": scope.select_related("organization").order_by("kind", "name", "pk"),
        "missing_cottages": owned_cottages(request.user).filter(resource__isnull=True),
        "form": form,
    }, status=400 if request.method == "POST" else 200)


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
@transaction.atomic
def edit_resource(request, resource_id=None, cottage_id=None):
    scope = resource_scope(request.user)
    if cottage_id is not None:
        cottage = get_object_or_404(
            owned_cottages(request.user).select_for_update(of=("self",)), pk=cottage_id,
        )
        resource = scope.filter(cottage=cottage).first()
        if resource:
            return redirect("owner_resource_edit", resource_id=resource.pk)
        resource = Resource(cottage=cottage, organization_id=cottage.organization_id,
                            kind=Resource.Kind.COTTAGE, name=cottage.name)
    else:
        resource = get_object_or_404(scope.select_for_update(), pk=resource_id)
    maintenance = request.method == "POST" and request.POST.get("action") == "maintenance"
    form = ResourceSettingsForm(
        request.POST if request.method == "POST" and not maintenance else None,
        instance=resource, label_suffix="",
    )
    maintenance_form = MaintenanceForm(request.POST if maintenance else None, label_suffix="")
    status = 200
    if maintenance and maintenance_form.is_valid():
        try:
            schedule_maintenance(scope, resource.pk, actor_id=request.user.pk, **maintenance_form.cleaned_data)
        except Resource.DoesNotExist as error:
            raise Http404 from error
        except BookingRejected as error:
            maintenance_form.add_error(None, str(error))
            status = 409
        else:
            return redirect("owner_resource_edit", resource_id=resource.pk)
    elif request.method == "POST" and not maintenance and form.is_valid():
        form.save()
        return redirect("owner_resources")
    elif request.method == "POST":
        status = 400
    return render(request, "bookings/owner_resource_edit.html", {
        "resource": resource,
        "slots": active_slots(timezone.now()).filter(
            resource_id=resource.pk, end_at__gt=timezone.now(),
        ).order_by("start_at")[:20] if resource.pk else [],
        "form": form,
        "maintenance_form": maintenance_form if resource.kind != Resource.Kind.COTTAGE else None,
    }, status=status)


@never_cache
@login_required
@require_POST
@transaction.atomic
def reopen_resource_slot(request, resource_id, slot_id):
    resource = get_object_or_404(
        resource_scope(request.user).exclude(kind=Resource.Kind.COTTAGE).select_for_update(),
        pk=resource_id,
    )
    slot = get_object_or_404(ResourceReservation, resource=resource, pk=slot_id,
                             source=ResourceReservation.Source.MAINTENANCE)
    if slot.status == ResourceReservation.Status.CONFIRMED:
        slot.status = ResourceReservation.Status.CANCELLED
        slot.save(update_fields=["status"])
    return redirect("owner_resource_edit", resource_id=resource.pk)


@never_cache
@login_required
@require_safe
def booking_promises(request, reference):
    if not settings.BOSOGO_PROMISE_ENGINE_ENABLED:
        raise Http404
    booking = get_object_or_404(managed_bookings(request.user.pk), reference=reference)
    return render(request, "bookings/owner_promises.html", {
        "booking": booking,
        "now": timezone.now(),
        "promises": booking.promises.prefetch_related("resources").order_by("due_at", "pk"),
        "slots": booking.resource_reservations.select_related("resource").order_by("start_at", "pk"),
    })


class SaunaFailureForm(forms.Form):
    sauna = forms.ModelChoiceField(queryset=Resource.objects.none(), label="Баня")


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def simulate(request):
    scope = resource_scope(request.user)
    form = SaunaFailureForm(request.POST if request.method == "POST" else None, label_suffix="")
    form.fields["sauna"].queryset = scope.filter(kind=Resource.Kind.SAUNA).order_by("name", "pk")
    hits = None
    if request.method == "POST" and form.is_valid():
        sauna = form.cleaned_data["sauna"]
        now = timezone.now()
        rows = list(active_slots(now).filter(
            resource=sauna, end_at__gt=now, start_at__lt=now + timedelta(days=7),
            booking__cottage__in=owned_cottages(request.user),
        ).select_related("booking", "booking__cottage").order_by("start_at", "pk")[:50])
        promises = {}
        for promise in Promise.objects.filter(
            resources=sauna, booking_id__in={row.booking_id for row in rows},
        ).order_by("due_at", "pk"):
            promises.setdefault(promise.booking_id, []).append(promise)
        hits = []
        for row in rows:
            booking = row.booking
            options = alternative_slots(
                Slot(sauna, row.start_at, row.end_at),
                local_time(booking.check_in, 14), local_time(booking.check_out, 12),
                booking.guest_count, now, booking.pk, sauna.pk,
            )
            hits.append((booking, row, promises.get(booking.pk, ()), options))
    return render(request, "bookings/owner_simulation.html", {
        "form": form, "hits": hits,
    }, status=400 if request.method == "POST" and form.errors else 200)
