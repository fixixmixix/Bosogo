import uuid

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from .models import Incident, Resource
from .promise_views import resource_scope
from .resource_incidents import owner_incidents, report_outage, resolve_outage
from .services import BookingRejected


class OutageForm(forms.Form):
    request_key = forms.UUIDField(widget=forms.HiddenInput())
    resource = forms.ModelChoiceField(queryset=Resource.objects.none(), label="Ресурс")
    description = forms.CharField(max_length=500, label="Что произошло", widget=forms.Textarea)
    expected_end = forms.DateTimeField(
        label="Ожидаемое восстановление по Бишкеку", required=False,
        widget=forms.DateTimeInput(attrs={"type": "datetime-local"}),
        help_text="Если срок неизвестен, ресурс будет закрыт до устранения инцидента.",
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
        "reservation__booking__cottage", "promise",
    ).order_by("reservation__booking_id", "reservation__start_at", "promise_id", "pk")
    return render(request, "bookings/owner_incident.html", {
        "incident": incident, "page": Paginator(impacts, 40).get_page(request.GET.get("page")),
    })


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
