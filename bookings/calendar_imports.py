from dataclasses import dataclass
from datetime import date, timedelta

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from icalendar import Calendar

from .dashboard import owned_cottages
from .models import Booking, CottageBlock
from .services import blocking_bookings, reopen_cottage_blocks, save_cottage_blocks


MAX_FILE_BYTES = 1024 * 1024
MAX_EVENTS = 1000
PREVIEW_SALT = "bookings.ical-import-preview"
PREVIEW_TTL_SECONDS = 15 * 60
DateSpan = tuple[date, date]


def merge_spans(spans):
    merged = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def read_ical(content):
    try:
        calendar = Calendar.from_ical(content.decode("utf-8-sig"))
    except (ValueError, TypeError, RecursionError) as error:
        raise forms.ValidationError("Не удалось прочитать файл iCal.") from error
    if not isinstance(calendar, Calendar) or calendar.errors or str(calendar.get("VERSION")) != "2.0":
        raise forms.ValidationError("Загрузите файл календаря iCal 2.0.")
    if str(calendar.get("METHOD", "PUBLISH")).upper() != "PUBLISH":
        raise forms.ValidationError("Нужен экспорт всего календаря, а не приглашение или изменение встречи.")
    events = [item for item in calendar.subcomponents if item.name != "VTIMEZONE"]
    if len(events) > MAX_EVENTS:
        raise forms.ValidationError("В файле должно быть не более 1000 событий.")

    spans = []
    for event in events:
        if event.name != "VEVENT" or event.errors:
            raise forms.ValidationError("Файл содержит повреждённое событие или неподдерживаемый компонент.")
        if str(event.get("STATUS", "")).upper() == "CANCELLED" or str(event.get("TRANSP", "OPAQUE")).upper() == "TRANSPARENT":
            continue
        if any(name in event for name in ("RRULE", "RDATE", "EXDATE", "EXRULE", "RECURRENCE-ID")):
            raise forms.ValidationError("Загрузите календарь с отдельными датами без повторяющихся событий.")
        start = getattr(event.get("DTSTART"), "dt", None)
        end = getattr(event.get("DTEND"), "dt", None)
        if type(start) is not date or ("DTEND" in event and type(end) is not date):
            raise forms.ValidationError("Импорт поддерживает события на весь день. Уберите время у событий.")
        if "DTEND" in event and "DURATION" in event:
            raise forms.ValidationError("У события должен быть один способ указать окончание.")
        if end is None:
            duration = getattr(event.get("DURATION"), "dt", timedelta(days=1))
            if not isinstance(duration, timedelta) or duration.days < 1 or duration.seconds or duration.microseconds:
                raise forms.ValidationError("Укажите длительность события в целых днях.")
            try:
                end = start + duration
            except OverflowError as error:
                raise forms.ValidationError("Событие выходит за диапазон дат.") from error
        if end <= start:
            raise forms.ValidationError("Дата окончания события должна быть позже начала.")
        spans.append((start, end))
    return merge_spans(spans)


class CalendarImportForm(forms.Form):
    calendar = forms.FileField(label="Файл iCal", widget=forms.FileInput(attrs={"accept": ".ics,text/calendar"}))

    def clean_calendar(self):
        upload = self.cleaned_data["calendar"]
        if upload.size > MAX_FILE_BYTES:
            raise forms.ValidationError("Размер файла должен быть не больше 1 МБ.")
        return read_ical(upload.read())


@dataclass(frozen=True)
class ImportPlan:
    additions: list[DateSpan]
    removals: list[CottageBlock]
    conflicts: list[DateSpan]

    def snapshot(self):
        return {
            "add": encode_spans(self.additions),
            "remove": [block.pk for block in self.removals],
        }


def encode_spans(spans):
    return [[start.isoformat(), end.isoformat()] for start, end in spans]


def uncovered_spans(spans, manual):
    result = []
    for start, end in spans:
        for blocked_start, blocked_end in manual:
            if blocked_end <= start:
                continue
            if blocked_start >= end:
                break
            if start < blocked_start:
                result.append((start, blocked_start))
            start = blocked_end
            if start >= end:
                break
        if start < end:
            result.append((start, end))
    return result


def plan_import(cottage, intervals, now):
    today = timezone.localdate(now)
    spans = [(max(start, today), end) for start, end in intervals if end > today]
    blocks = list(CottageBlock.objects.filter(
        cottage=cottage, reopened_at__isnull=True, check_out__gt=today,
    ).order_by("pk"))
    manual = merge_spans((block.check_in, block.check_out) for block in blocks if not block.imported_from_ical)
    desired = uncovered_spans(spans, manual)
    incoming = set(desired)
    existing = {
        (max(block.check_in, today), block.check_out): block for block in blocks if block.imported_from_ical
    }
    conflicts = []
    if desired:
        bookings = blocking_bookings(
            Booking.objects.filter(cottage=cottage), check_in=desired[0][0], check_out=desired[-1][1], now=now,
        ).values_list("check_in", "check_out")
        for start, end in bookings:
            if any(start < candidate_end and end > candidate_start for candidate_start, candidate_end in desired):
                conflicts.append((start, end))
    return ImportPlan(
        sorted(incoming - existing.keys()),
        [block for span, block in existing.items() if span not in incoming],
        sorted(set(conflicts)),
    )


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def cottage_ical_import(request, cottage_id):
    if not 0 < cottage_id <= 2**63 - 1:
        raise Http404
    scope = owned_cottages(request.user)
    cottage = get_object_or_404(scope, pk=cottage_id)
    action = request.POST.get("action")
    form = CalendarImportForm(
        request.POST if action == "preview" else None, request.FILES if action == "preview" else None,
    )
    plan = None
    intervals = []
    issue = ""
    status = 200
    if request.method == "POST":
        if action == "preview":
            if form.is_valid():
                intervals = form.cleaned_data["calendar"]
                plan = plan_import(cottage, intervals, timezone.now())
            else:
                status = 400
        elif action == "apply":
            try:
                token = request.POST.get("preview", "")
                if len(token) > 100_000:
                    raise signing.BadSignature
                payload = signing.loads(token, salt=PREVIEW_SALT, max_age=PREVIEW_TTL_SECONDS)
                if payload["cottage"] != cottage_id or payload["user"] != request.user.pk:
                    raise signing.BadSignature
                intervals = [(date.fromisoformat(start), date.fromisoformat(end)) for start, end in payload["intervals"]]
            except signing.BadSignature:
                issue = "Предпросмотр устарел или недоступен. Загрузите файл ещё раз."
                status = 409
            else:
                with transaction.atomic():
                    cottage = get_object_or_404(scope.select_for_update(of=("self",)), pk=cottage_id)
                    now = timezone.now()
                    plan = plan_import(cottage, intervals, now)
                    if plan.conflicts or (plan.snapshot() != payload["plan"] and (plan.additions or plan.removals)):
                        issue = "Занятость изменилась. Проверьте обновлённый предпросмотр."
                        status = 409
                    else:
                        if plan.removals:
                            reopen_cottage_blocks(plan.removals, now)
                        if plan.additions:
                            save_cottage_blocks(cottage, [
                                CottageBlock(cottage=cottage, check_in=start, check_out=end, imported_from_ical=True,
                                             reason=CottageBlock.Reason.OTHER)
                                for start, end in plan.additions
                            ], request.user.pk)
                        messages.success(request, "Календарь синхронизирован.")
                        return redirect("owner_cottage_ical_import", cottage_id=cottage.pk)
        else:
            raise Http404

    preview = ""
    if plan and not plan.conflicts and (plan.additions or plan.removals):
        preview = signing.dumps({
            "cottage": cottage_id, "user": request.user.pk, "intervals": encode_spans(intervals),
            "plan": plan.snapshot(),
        }, salt=PREVIEW_SALT, compress=True)
    imported = CottageBlock.objects.filter(
        cottage=cottage, imported_from_ical=True, reopened_at__isnull=True, check_out__gt=timezone.localdate(),
    ).count()
    return render(request, "bookings/owner_cottage_ical_import.html", {
        "cottage": cottage, "form": form, "plan": plan, "issue": issue, "preview": preview, "imported": imported,
    }, status=status)
