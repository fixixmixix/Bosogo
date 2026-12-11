import csv
from heapq import merge

from django.db.models import Sum
from django.http import StreamingHttpResponse
from django.utils.translation import gettext_lazy as _

from .models import BookingDepositMovement, BookingPayment, LateTransfer


BOOKING_COLUMNS = (
    _("Бронь"), _("Объект"), _("Статус"), _("Источник"), _("Дата создания UTC"), _("Заезд"), _("Выезд"),
    _("Гость"), _("Телефон"), _("Стоимость, сом"), _("Получено, сом"), _("Остаток, сом"),
)
PAYMENT_COLUMNS = (
    _("Дата UTC"), _("Бронь"), _("Зачтено в бронь"), _("Объект"), _("Операция"), _("Способ"), _("Сумма, сом"),
)

DEPOSIT_COLUMNS = (
    _("Дата UTC"), _("Бронь"), _("Объект"), _("Операция"), _("Сумма, сом"), _("Комментарий"), _("Записал"),
)


class CsvBuffer:
    def write(self, value):
        return value


def spreadsheet_cell(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def csv_response(filename, columns, rows):
    writer = csv.writer(CsvBuffer())
    # Resolve lazy translations while the request's language is active.
    header = writer.writerow(columns)

    def content():
        yield "\ufeff"
        yield header
        for row in rows:
            yield writer.writerow(spreadsheet_cell(value) for value in row)

    response = StreamingHttpResponse(content(), content_type="text/csv; charset=utf-8")
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def booking_rows(bookings):
    bookings = bookings.select_related("cottage").order_by("created_at", "pk").annotate(
        supplements=Sum(BookingPayment.net_amount("payments__"), default=0),
    )
    for booking in bookings.iterator():
        paid = (booking.prepayment_amount or 0) + booking.supplements
        status = "Резерв истёк" if booking.hold_expired else booking.get_status_display()
        yield (
            str(booking.reference), booking.cottage.name, status, booking.get_source_display(),
            booking.created_at.isoformat(), booking.check_in.isoformat(), booking.check_out.isoformat(),
            booking.guest_name, booking.guest_phone, booking.total_price, paid, booking.total_price - paid,
        )


def payment_rows(bookings):
    prepayments = bookings.filter(
        prepaid_at__isnull=False, prepayment_amount__gt=0, applied_late_transfer__isnull=True,
    ).select_related("cottage").order_by("prepaid_at", "pk")
    supplements = BookingPayment.objects.filter(booking__in=bookings).select_related(
        "booking__cottage",
    ).order_by("recorded_at", "pk")
    late_transfers = LateTransfer.objects.filter(booking__in=bookings).select_related(
        "booking__cottage", "replacement",
    )
    refunds = late_transfers.filter(resolved_at__isnull=False, replacement__isnull=True)
    return merge(
        (
            (booking.prepaid_at.isoformat(), str(booking.reference), "", booking.cottage.name,
             "Предоплата", "", booking.prepayment_amount)
            for booking in prepayments.iterator()
        ),
        (
            (payment.recorded_at.isoformat(), str(payment.booking.reference), "", payment.booking.cottage.name,
             payment.get_kind_display(), payment.get_method_display(),
             -payment.amount if payment.kind == BookingPayment.Kind.REFUND else payment.amount)
            for payment in supplements.iterator()
        ),
        (
            (transfer.recorded_at.isoformat(), str(transfer.booking.reference),
             str(transfer.replacement.reference) if transfer.replacement_id else "",
             transfer.booking.cottage.name, "Поздний перевод", "Перевод", transfer.amount)
            for transfer in late_transfers.order_by("recorded_at", "pk").iterator()
        ),
        (
            (transfer.resolved_at.isoformat(), str(transfer.booking.reference), "",
             transfer.booking.cottage.name, "Возврат позднего перевода", "", -transfer.amount)
            for transfer in refunds.order_by("resolved_at", "pk").iterator()
        ),
        key=lambda row: row[0],
    )


def deposit_rows(bookings):
    movements = BookingDepositMovement.objects.filter(booking__in=bookings).select_related(
        "booking__cottage", "recorded_by",
    ).order_by("recorded_at", "pk")
    for movement in movements.iterator():
        yield (
            movement.recorded_at.isoformat(), str(movement.booking.reference), movement.booking.cottage.name,
            movement.get_kind_display(), movement.amount, movement.note,
            movement.recorded_by.get_username() if movement.recorded_by else "",
        )


def report_rows(report, include_demo):
    start, end = report["period"]
    yield "Период", "Начало", start.isoformat()
    yield "Период", "Конец", end.isoformat()
    yield "Период", "Демоданные", "Да" if include_demo else "Нет"
    for label, total in report["metrics"]:
        yield "События", label, total
    for label, holds, confirmed, cancelled, converted, rate in report["sources"]:
        yield label, "Резервы", holds
        yield label, "Подтверждения", confirmed
        yield label, "Отмены", cancelled
        yield label, "Подтверждённые резервы периода", converted
        yield label, "Конверсия резервов, %", rate
    occupancy = report["occupancy"]
    if occupancy["last_night"]:
        yield "Загрузка", "Первая ночь", occupancy["start"].isoformat()
        yield "Загрузка", "Последняя ночь", occupancy["last_night"].isoformat()
    yield "Загрузка", "Доступные ночи", occupancy["available"]
    yield "Загрузка", "Забронированные ночи", occupancy["booked"]
    yield "Загрузка", "Ночи закрыты владельцем", occupancy["closed"]
    yield "Загрузка", "Доля забронированных, %", occupancy["rate"]
    yield "Касса", "Платежи", report["receipts"]["count"]
    yield "Касса", "Получено до вычета возвратов", report["receipts"]["total"]
    for label, amount in report["cash_totals"]:
        yield "Касса", label, amount
    for label, amount in report["deposits"]:
        yield "Залоги", label, amount
    yield "Уборка", "Открыты дольше 24 часов", report["cleaning_delay"]["overdue"]
    yield "Уборка", "Завершены позже 24 часов", report["cleaning_delay"]["completed_late"]
    reliability = report.get("reliability")
    if reliability:
        for label, amount in reliability["incident_metrics"]:
            yield "Надёжность", label, amount
        for label, due, checked, rate in [reliability["check_totals"], *reliability["checks"]]:
            section = f"Проверки · {label}"
            yield section, "Обязательных проверок со сроком в периоде", due
            yield section, "Зафиксировано к сроку", checked
            yield section, "Доля, %", rate
