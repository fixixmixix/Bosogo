from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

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
from django.utils.translation import gettext_lazy as _
from icalendar import Calendar

from .calendar_network import CalendarDownloadError, MAX_FILE_BYTES, SYNC_INTERVAL_MINUTES, download_calendar
from .calendar_recurrence import excluded_dates, expanded_dates
from .dashboard import owned_cottages
from .models import Booking, CottageBlock, CottageCalendarSource
from .promises import LOCAL, local_time
from .services import blocking_bookings, reopen_cottage_blocks, save_cottage_blocks


MAX_EVENTS = 1000
PREVIEW_SALT = "bookings.ical-import-preview"
PREVIEW_TTL_SECONDS = 15 * 60
ONE_DAY = timedelta(days=1)
DateSpan = tuple[date, date]


def merge_spans(spans):
    merged = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def local_calendar_datetime(property_value):
    value = property_value.dt
    if timezone.is_naive(value):
        if "TZID" in property_value.params:
            raise forms.ValidationError(_("Не удалось определить часовой пояс события."))
        value = timezone.make_aware(value, LOCAL)
    return timezone.localtime(value, LOCAL)


def timed_event_span(event, start, end):
    if not isinstance(start, datetime) or not isinstance(end, datetime):
        raise forms.ValidationError(_("Для события со временем укажите дату и время начала и окончания."))
    try:
        begins = local_calendar_datetime(event["DTSTART"])
        ends = local_calendar_datetime(event["DTEND"])
        if ends.astimezone(UTC) <= begins.astimezone(UTC):
            raise forms.ValidationError(_("Время окончания события должно быть позже начала."))
        first_night = begins.date()
        if begins < local_time(first_night, 12):
            first_night -= ONE_DAY
        last_boundary = ends.date()
        if ends > local_time(last_boundary, 14):
            last_boundary += ONE_DAY
        # A daytime closure still has to block stays that continue through the turnover gap.
        return first_night, max(last_boundary, first_night + ONE_DAY)
    except OverflowError as error:
        raise forms.ValidationError(_("Событие выходит за диапазон дат.")) from error


def read_ical(content):
    try:
        calendar = Calendar.from_ical(content.decode("utf-8-sig"))
    except (ValueError, TypeError, RecursionError) as error:
        raise forms.ValidationError(_("Не удалось прочитать файл iCal.")) from error
    if not isinstance(calendar, Calendar) or calendar.errors or str(calendar.get("VERSION")) != "2.0":
        raise forms.ValidationError(_("Загрузите файл календаря iCal 2.0."))
    if str(calendar.get("METHOD", "PUBLISH")).upper() != "PUBLISH":
        raise forms.ValidationError(_("Нужен экспорт всего календаря, а не приглашение или изменение встречи."))
    events = [item for item in calendar.subcomponents if item.name != "VTIMEZONE"]
    if len(events) > MAX_EVENTS:
        raise forms.ValidationError(_("В файле должно быть не более 1000 событий."))

    spans = []
    occurrences = 0
    for event in events:
        if event.name != "VEVENT" or event.errors:
            raise forms.ValidationError(_("Файл содержит повреждённое событие или неподдерживаемый компонент."))
        if "RECURRENCE-ID" in event:
            raise forms.ValidationError(_("Отдельные изменения событий серии пока не поддерживаются."))
        if str(event.get("STATUS", "")).upper() == "CANCELLED" or str(event.get("TRANSP", "OPAQUE")).upper() == "TRANSPARENT":
            continue
        recurring = "RRULE" in event
        if "RDATE" in event or "EXRULE" in event or ("EXDATE" in event and not recurring):
            raise forms.ValidationError(_("Правило повторения содержит неподдерживаемые исключения."))
        start = getattr(event.get("DTSTART"), "dt", None)
        end = getattr(event.get("DTEND"), "dt", None)
        if "DTEND" in event and "DURATION" in event:
            raise forms.ValidationError(_("У события должен быть один способ указать окончание."))
        if isinstance(start, datetime) or isinstance(end, datetime):
            if recurring:
                raise forms.ValidationError(_("Повторения поддерживаются только для событий на весь день."))
            spans.append(timed_event_span(event, start, end))
            occurrences += 1
            if occurrences > MAX_EVENTS:
                raise forms.ValidationError(_("Суммарное число событий с повторениями должно быть не больше 1000."))
            continue
        if type(start) is not date or ("DTEND" in event and type(end) is not date):
            raise forms.ValidationError(_("Укажите дату начала и проверьте формат окончания события."))
        if end is None:
            duration = getattr(event.get("DURATION"), "dt", ONE_DAY)
            if not isinstance(duration, timedelta) or duration.days < 1 or duration.seconds or duration.microseconds:
                raise forms.ValidationError(_("Укажите длительность события в целых днях."))
            try:
                end = start + duration
            except OverflowError as error:
                raise forms.ValidationError(_("Событие выходит за диапазон дат.")) from error
        if end <= start:
            raise forms.ValidationError(_("Дата окончания события должна быть позже начала."))
        starts = expanded_dates(event, start, MAX_EVENTS - occurrences) if recurring else [start]
        occurrences += len(starts)
        if occurrences > MAX_EVENTS:
            raise forms.ValidationError(_("Суммарное число событий с повторениями должно быть не больше 1000."))
        excluded = excluded_dates(event) if recurring else set()
        duration = end - start
        try:
            spans.extend((day, day + duration) for day in starts if day not in excluded)
        except OverflowError as error:
            raise forms.ValidationError(_("Одно из повторений выходит за диапазон дат.")) from error
    return merge_spans(spans)


class CalendarImportForm(forms.Form):
    calendar = forms.FileField(label=_("Файл iCal"), widget=forms.FileInput(attrs={"accept": ".ics,text/calendar"}))

    def clean_calendar(self):
        upload = self.cleaned_data["calendar"]
        if upload.size > MAX_FILE_BYTES:
            raise forms.ValidationError(_("Размер файла должен быть не больше 1 МБ."))
        return read_ical(upload.read())


class CalendarURLForm(forms.Form):
    url = forms.URLField(
        label=_("HTTPS-ссылка на календарь"), max_length=2048, assume_scheme="https",
        widget=forms.URLInput(attrs={"autocomplete": "off"}),
    )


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


def apply_import_plan(cottage, plan, now, actor_id):
    if plan.removals:
        reopen_cottage_blocks(plan.removals, now)
    if plan.additions:
        save_cottage_blocks(cottage, [
            CottageBlock(cottage=cottage, check_in=start, check_out=end, imported_from_ical=True,
                         reason=CottageBlock.Reason.OTHER)
            for start, end in plan.additions
        ], actor_id)


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def cottage_ical_import(request, cottage_id):
    if not 0 < cottage_id <= 2**63 - 1:
        raise Http404
    scope = owned_cottages(request.user)
    cottage = get_object_or_404(scope, pk=cottage_id)
    action = request.POST.get("action")
    source = getattr(cottage, "calendar_source", None)
    form = CalendarImportForm(
        request.POST if action == "preview" else None, request.FILES if action == "preview" else None,
    )
    url_form = CalendarURLForm(request.POST if action == "preview-url" else None)
    source_url = ""
    plan = None
    intervals = []
    issue = ""
    status = 200
    if request.method == "POST":
        if action in ("preview", "preview-url"):
            if source is not None:
                issue = _("Отключите текущий источник перед подключением другого календаря.")
                status = 409
            else:
                try:
                    if action == "preview-url" and url_form.is_valid():
                        source_url = url_form.cleaned_data["url"]
                        intervals = read_ical(download_calendar(source_url))
                        plan = plan_import(cottage, intervals, timezone.now())
                    elif action == "preview" and form.is_valid():
                        intervals = form.cleaned_data["calendar"]
                        plan = plan_import(cottage, intervals, timezone.now())
                    else:
                        status = 400
                except (CalendarDownloadError, forms.ValidationError) as error:
                    url_form.add_error("url", str(error) if isinstance(error, CalendarDownloadError) else error)
                    status = 400
        elif action == "disconnect":
            with transaction.atomic():
                cottage = get_object_or_404(scope.select_for_update(of=("self",)), pk=cottage_id)
                CottageCalendarSource.objects.filter(cottage=cottage).delete()
            messages.success(request, _("Автообновление отключено. Загруженные даты сохранены."))
            return redirect("owner_cottage_ical_import", cottage_id=cottage.pk)
        elif action == "apply":
            try:
                token = request.POST.get("preview", "")
                if len(token) > 100_000:
                    raise signing.BadSignature
                payload = signing.loads(token, salt=PREVIEW_SALT, max_age=PREVIEW_TTL_SECONDS)
                if payload["cottage"] != cottage_id or payload["user"] != request.user.pk:
                    raise signing.BadSignature
                intervals = [(date.fromisoformat(start), date.fromisoformat(end)) for start, end in payload["intervals"]]
                source_url = payload.get("url", "")
            except signing.BadSignature:
                issue = _("Предпросмотр устарел или недоступен. Проверьте календарь ещё раз.")
                status = 409
            else:
                with transaction.atomic():
                    cottage = get_object_or_404(scope.select_for_update(of=("self",)), pk=cottage_id)
                    now = timezone.now()
                    source = CottageCalendarSource.objects.filter(cottage=cottage).first()
                    if source is not None:
                        if source_url == source.url and source.configured_by_id == request.user.pk:
                            return redirect("owner_cottage_ical_import", cottage_id=cottage.pk)
                        issue = _("У домика уже подключён внешний календарь.")
                        status = 409
                    else:
                        plan = plan_import(cottage, intervals, now)
                        if plan.conflicts or (plan.snapshot() != payload["plan"] and (plan.additions or plan.removals)):
                            issue = _("Занятость изменилась. Проверьте обновлённый предпросмотр.")
                            status = 409
                        else:
                            apply_import_plan(cottage, plan, now, request.user.pk)
                            if source_url:
                                CottageCalendarSource.objects.create(
                                    cottage=cottage, url=source_url, configured_by=request.user,
                                    state=CottageCalendarSource.State.SYNCED,
                                    last_success_at=now, last_attempt_at=now,
                                    next_sync_at=now + timedelta(minutes=SYNC_INTERVAL_MINUTES),
                                )
                            messages.success(request, _("Календарь синхронизирован."))
                            return redirect("owner_cottage_ical_import", cottage_id=cottage.pk)
        else:
            raise Http404

    preview = ""
    if plan and not plan.conflicts and (plan.additions or plan.removals or source_url):
        preview = signing.dumps({
            "cottage": cottage_id, "user": request.user.pk, "intervals": encode_spans(intervals),
            "plan": plan.snapshot(),
            "url": source_url,
        }, salt=PREVIEW_SALT, compress=True)
    imported = CottageBlock.objects.filter(
        cottage=cottage, imported_from_ical=True, reopened_at__isnull=True, check_out__gt=timezone.localdate(),
    ).count()
    sync_conflicts = [
        (date.fromisoformat(start), date.fromisoformat(end))
        for start, end in source.conflict_spans
    ] if source else []
    return render(request, "bookings/owner_cottage_ical_import.html", {
        "cottage": cottage, "form": form, "plan": plan, "issue": issue, "preview": preview, "imported": imported,
        "source": source, "sync_conflicts": sync_conflicts, "url_form": url_form, "connecting": bool(source_url),
    }, status=status)
