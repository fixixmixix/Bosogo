import uuid
from datetime import timedelta

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import BooleanField, ExpressionWrapper, Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe
from django.utils.translation import gettext_lazy as _

from .dashboard import owned_cottages, owner_memberships
from .forms import ResourceSettingsForm
from .incidents import InvalidIncidentPhoto, MAX_PHOTO_BYTES
from .models import Booking, Evidence, Membership, Organization, Promise, Resource, ResourceReservation
from .promises import Slot, active_slots, alternative_slots, local_time, schedule_maintenance, within_weekly_hours
from .readiness import (
    CHECK_POLICIES, PHOTO_RETENTION, assess, can_check, change_policy, latest_cottage_incident,
    preparation, record_evidence, with_latest_evidence,
)
from .services import BookingRejected, managed_bookings


def resource_scope(user):
    owners = owner_memberships(user)
    if not settings.BOSOGO_PROMISE_ENGINE_ENABLED or not owners.exists():
        raise Http404
    return Resource.objects.filter(organization_id__in=owners.values("organization_id"))


class AddResourceForm(forms.Form):
    organization = forms.ModelChoiceField(queryset=Organization.objects.none(), label=_("Организация"))
    name = forms.CharField(max_length=120, label=_("Название"))
    kind = forms.ChoiceField(choices=Resource.Kind.choices[1:], label=_("Тип"))


class MaintenanceForm(forms.Form):
    start_at = forms.DateTimeField(label=_("Закрыть с"), widget=forms.DateTimeInput(attrs={"type": "datetime-local"}))
    end_at = forms.DateTimeField(label=_("Открыть с"), widget=forms.DateTimeInput(attrs={"type": "datetime-local"}))


class WeeklyHoursForm(forms.Form):
    DAYS = (_("Понедельник"), _("Вторник"), _("Среда"), _("Четверг"), _("Пятница"), _("Суббота"), _("Воскресенье"))
    enabled = forms.BooleanField(label=_("Ограничивать бронирование графиком"), required=False)

    def __init__(self, *args, hours, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial["enabled"] = hours is not None
        for day, label in enumerate(self.DAYS):
            opens, closes = (hours or {}).get(str(day), ("", ""))
            for edge, suffix, initial in (("start", _("начало"), opens), ("end", _("конец"), closes)):
                self.fields[f"{day}_{edge}"] = forms.TimeField(
                    label=f"{label}, {suffix}", required=False, initial=initial, input_formats=["%H:%M"],
                    widget=forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
                )

    def clean(self):
        data = super().clean()
        if not data.get("enabled"):
            data["hours"] = None
            return data
        hours = {}
        for day in range(len(self.DAYS)):
            opens, closes = data.get(f"{day}_start"), data.get(f"{day}_end")
            if (opens is None) != (closes is None) or (opens is not None and opens == closes):
                self.add_error(f"{day}_end", _("Укажите два разных времени или оставьте оба поля пустыми."))
            elif opens is not None and closes is not None:
                hours[str(day)] = (opens.isoformat(timespec="minutes"), closes.isoformat(timespec="minutes"))
        data["hours"] = hours
        return data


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
    action = request.POST.get("action", "settings") if request.method == "POST" else None
    if action not in (None, "settings", "maintenance", "weekly-hours"):
        raise Http404
    timed_resource = resource.kind != Resource.Kind.COTTAGE
    if action in ("maintenance", "weekly-hours") and not timed_resource:
        raise Http404
    form = ResourceSettingsForm(
        request.POST if action == "settings" else None,
        instance=resource, label_suffix="",
    )
    maintenance_form = MaintenanceForm(request.POST if action == "maintenance" else None, label_suffix="")
    hours_form = WeeklyHoursForm(
        request.POST if action == "weekly-hours" else None, hours=resource.weekly_hours, label_suffix="",
    ) if timed_resource else None
    status = 200
    now = timezone.now()
    slots = active_slots(now).filter(resource_id=resource.pk, end_at__gt=now).order_by("start_at")
    if action == "maintenance" and maintenance_form.is_valid():
        try:
            schedule_maintenance(scope, resource.pk, actor_id=request.user.pk, **maintenance_form.cleaned_data)
        except Resource.DoesNotExist as error:
            raise Http404 from error
        except BookingRejected as error:
            maintenance_form.add_error(None, str(error))
            status = 409
        else:
            return redirect("owner_resource_edit", resource_id=resource.pk)
    elif action == "weekly-hours" and hours_form.is_valid():
        hours = hours_form.cleaned_data["hours"]
        bookings = slots.filter(source=ResourceReservation.Source.BOOKING)
        if hours is not None and any(
            not within_weekly_hours(hours, max(start, now), end)
            for start, end in bookings.values_list("start_at", "end_at").iterator()
        ):
            hours_form.add_error(None, _("Новый график пересекается с действующей бронью или резервом."))
            status = 409
        else:
            resource.weekly_hours = hours
            resource.save(update_fields=["weekly_hours", "updated_at"])
            return redirect("owner_resource_edit", resource_id=resource.pk)
    elif action == "settings" and form.is_valid():
        staff = form.cleaned_data.get("staff_member")
        if staff is not None:
            still_eligible = form.fields["staff_member"].queryset.select_for_update(of=("self",)).filter(
                pk=staff.pk,
            ).exists()
            if not still_eligible or Resource.objects.filter(staff_member=staff).exclude(pk=resource.pk).exists():
                form.add_error("staff_member", _("Смотритель недоступен или уже привязан к другому ресурсу."))
        if not form.errors:
            form.save()
            return redirect("owner_resources")
        status = 409
    elif request.method == "POST":
        status = 400
    return render(request, "bookings/owner_resource_edit.html", {
        "resource": resource,
        "slots": slots[:20] if resource.pk else [],
        "form": form,
        "maintenance_form": maintenance_form if timed_resource else None,
        "hours_form": hours_form,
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
    booking = get_object_or_404(
        managed_bookings(request.user.pk).select_related("cottage__resource"), reference=reference,
    )
    now = timezone.now()
    prep = preparation(booking, now)
    incident_at = latest_cottage_incident(booking)
    promises = with_latest_evidence(booking.promises.order_by("due_at", "pk"))
    return render(request, "bookings/owner_promises.html", {
        "booking": booking,
        "now": now,
        "preparation": prep if can_check(booking, now) else None,
        "rows": [(promise, *assess(promise, prep, incident_at, now)) for promise in promises],
        "slots": booking.resource_reservations.select_related("resource").order_by("start_at", "pk"),
    })


class EvidenceForm(forms.Form):
    CHECK_LABELS = {
        Promise.Kind.CLEANLINESS: _("Я проверил постель, санузел и кухню после уборки"),
        Promise.Kind.ACCESS: _("Я проверил, что домик открывается по согласованной инструкции"),
        Promise.Kind.HEATING: _("Я проверил работу отопления в домике"),
        Promise.Kind.HOT_WATER: _("Я проверил наличие горячей воды"),
        Promise.Kind.WIFI: _("Я проверил подключение к Wi-Fi и доступ в интернет"),
    }

    version = forms.IntegerField(min_value=1, widget=forms.HiddenInput())
    request_key = forms.UUIDField(widget=forms.HiddenInput())
    checked = forms.BooleanField(label=_("Я лично проверил выполнение этого обещания"))
    description = forms.CharField(label=_("Результат проверки"), max_length=500, required=False, widget=forms.Textarea)
    photo = forms.FileField(
        label=_("Фото JPEG, до 2 МБ"), required=False, widget=forms.ClearableFileInput(attrs={"accept": "image/jpeg"}),
    )

    def __init__(self, *args, promise_kind, **kwargs):
        super().__init__(*args, **kwargs)
        if promise_kind in self.CHECK_LABELS:
            self.fields["checked"].label = self.CHECK_LABELS[promise_kind]

    def clean_photo(self):
        photo = self.cleaned_data["photo"]
        if photo is None:
            return None
        if photo.size > MAX_PHOTO_BYTES:
            raise forms.ValidationError(_("Файл должен быть не больше 2 МБ."))
        return photo.read(MAX_PHOTO_BYTES + 1)


class PolicyForm(forms.Form):
    version = forms.IntegerField(min_value=1, widget=forms.HiddenInput())
    policy = forms.ChoiceField(label=_("Способ проверки"), choices=[(policy, policy.label) for policy in CHECK_POLICIES])


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def promise_check(request, reference, promise_id):
    if not settings.BOSOGO_PROMISE_ENGINE_ENABLED or not 0 < promise_id <= 2**63 - 1:
        raise Http404
    booking = get_object_or_404(managed_bookings(request.user.pk), reference=reference)
    promise = get_object_or_404(booking.promises, pk=promise_id)
    now = timezone.now()
    owner = owner_memberships(request.user).filter(organization_id=booking.cottage.organization_id).exists()
    editable = can_check(booking, now) and promise.state not in (Promise.State.FULFILLED, Promise.State.WAIVED)
    action = request.POST.get("action") if request.method == "POST" else None
    if request.method == "POST" and (action not in ("record", "policy") or (action == "policy" and not owner)):
        raise Http404
    form = EvidenceForm(
        request.POST if action == "record" else None, request.FILES if action == "record" else None,
        initial={"version": promise.version, "request_key": uuid.uuid4()},
        promise_kind=promise.kind, label_suffix="",
    )
    policy = PolicyForm(
        request.POST if action == "policy" else None,
        initial={"version": promise.version, "policy": promise.verification_policy}, label_suffix="",
    )
    status = 200
    if request.method == "POST":
        submitted = form if action == "record" else policy
        status = 400
        if submitted.is_valid():
            data = submitted.cleaned_data.copy()
            try:
                if action == "record":
                    data.pop("checked")
                    record_evidence(request.user.pk, reference, promise.pk, **data)
                else:
                    change_policy(request.user.pk, reference, promise.pk, **data)
            except (Booking.DoesNotExist, Membership.DoesNotExist, Promise.DoesNotExist) as error:
                raise Http404 from error
            except InvalidIncidentPhoto as error:
                form.add_error("photo", str(error))
            except BookingRejected as error:
                submitted.add_error(None, str(error))
                status = 409
            else:
                messages.success(request, _("Проверка записана.") if action == "record" else _("Способ проверки сохранён."))
                return redirect("owner_promise_check", reference=reference, promise_id=promise.pk)
    history = promise.evidence.defer("photo").select_related("created_by").annotate(
        photo_available=ExpressionWrapper(
            Q(photo__isnull=False, created_at__gt=now - PHOTO_RETENTION), output_field=BooleanField(),
        ),
    ).order_by("-created_at", "-pk")
    return render(request, "bookings/owner_promise_check.html", {
        "booking": booking, "promise": promise, "form": form, "policy": policy,
        "can_record": editable and promise.verification_policy in CHECK_POLICIES,
        "can_edit_policy": editable and owner,
        "history": Paginator(history, 15).get_page(request.GET.get("page")),
    }, status=status)


@never_cache
@login_required
@require_safe
def evidence_photo(request, reference, evidence_id):
    if not settings.BOSOGO_PROMISE_ENGINE_ENABLED or not 0 < evidence_id <= 2**63 - 1:
        raise Http404
    evidence = get_object_or_404(
        Evidence.objects.filter(promise__booking__in=managed_bookings(request.user.pk)).only("photo"),
        pk=evidence_id, promise__booking__reference=reference,
        photo__isnull=False, created_at__gt=timezone.now() - PHOTO_RETENTION,
    )
    return HttpResponse(bytes(evidence.photo), content_type="image/jpeg", headers={
        "Content-Disposition": 'inline; filename="evidence.jpg"',
        "X-Content-Type-Options": "nosniff",
    })


class SaunaFailureForm(forms.Form):
    sauna = forms.ModelChoiceField(queryset=Resource.objects.none(), label=_("Баня"))


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def simulate(request):
    scope = resource_scope(request.user)
    form = SaunaFailureForm(request.POST if request.method == "POST" else None, label_suffix="")
    form.fields["sauna"].queryset = scope.filter(kind=Resource.Kind.SAUNA).order_by("name", "pk")
    hits = None
    sauna = None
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
    summary = None
    if hits is not None:
        covered = sum(1 for hit in hits if hit[3])
        summary = {"affected": len(hits), "covered": covered, "uncovered": len(hits) - covered}
    return render(request, "bookings/owner_simulation.html", {
        "form": form, "hits": hits, "sauna": sauna, "summary": summary,
    }, status=400 if request.method == "POST" and form.errors else 200)
