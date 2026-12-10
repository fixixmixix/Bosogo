import re
from calendar import monthrange
from datetime import date, datetime, time
from itertools import islice

from dateutil.rrule import DAILY, MONTHLY, WEEKLY, rrule, weekday
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _


FREQUENCIES = {"DAILY": DAILY, "WEEKLY": WEEKLY, "MONTHLY": MONTHLY}
WEEKDAYS = {name: day for day, name in enumerate(("MO", "TU", "WE", "TH", "FR", "SA", "SU"))}
RULE_FIELDS = {"FREQ", "INTERVAL", "COUNT", "UNTIL", "BYDAY", "WKST", "BYMONTHDAY"}


def rule_value(rule, field, default=None):
    values = rule.get(field, [default])
    if len(values) != 1:
        raise ValidationError(_("Правило повторения содержит несколько значений одного параметра."))
    return values[0]


def monthly_weekdays(rule, start):
    days_in_month = monthrange(start.year, start.month)[1]
    ordinal_from_start = (start.day - 1) // 7 + 1
    ordinal_from_end = -((days_in_month - start.day) // 7 + 1)

    weekdays = []
    for entry in rule["BYDAY"]:
        match = re.fullmatch(r"([+-]?0?[1-5])([A-Z]{2})", str(entry))
        if match is None or match[2] not in WEEKDAYS:
            raise ValidationError(_("Для ежемесячного дня недели укажите его номер от 1 до 5 или от −5 до −1 с конца месяца."))
        weekdays.append(weekday(WEEKDAYS[match[2]], int(match[1])))
    if not any(day.weekday == start.weekday() and day.n in (ordinal_from_start, ordinal_from_end) for day in weekdays):
        raise ValidationError(_("Дата начала серии должна совпадать с одним из дней повторения."))
    return weekdays


def expanded_dates(event, start, limit):
    rule = event["RRULE"]
    if not hasattr(rule, "keys") or set(rule) - RULE_FIELDS:
        raise ValidationError(_("Правило повторения содержит неподдерживаемые параметры."))
    freq = FREQUENCIES.get(str(rule_value(rule, "FREQ")))
    interval = rule_value(rule, "INTERVAL", 1)
    count = rule_value(rule, "COUNT")
    until = rule_value(rule, "UNTIL")
    if freq is None or not 1 <= interval <= 366:
        raise ValidationError(_("Допустимы ежедневные, еженедельные и ежемесячные повторения с интервалом от 1 до 366."))
    if (count is None) == (until is None):
        raise ValidationError(_("Для серии укажите либо число повторений, либо дату окончания."))
    if count is not None and not 1 <= count <= limit:
        raise ValidationError(_("Суммарное число событий с повторениями должно быть не больше 1000."))
    if until is not None and (type(until) is not date or until < start):
        raise ValidationError(_("Дата окончания серии должна быть не раньше её начала."))

    if freq == DAILY and "BYDAY" in rule:
        raise ValidationError(_("Дни недели можно выбирать для еженедельных и ежемесячных повторений."))
    if freq != WEEKLY and "WKST" in rule:
        raise ValidationError(_("Начало недели можно задавать только для еженедельных повторений."))
    if freq != MONTHLY and "BYMONTHDAY" in rule:
        raise ValidationError(_("Числа месяца можно выбирать только для ежемесячных повторений."))
    if freq == MONTHLY and "BYDAY" in rule and "BYMONTHDAY" in rule:
        raise ValidationError(_("Для ежемесячной серии выберите числа месяца или порядковые дни недели."))

    weekdays = None
    week_start = WEEKDAYS["MO"]
    if freq == WEEKLY:
        days = rule.get("BYDAY", [tuple(WEEKDAYS)[start.weekday()]])
        week_start = WEEKDAYS.get(str(rule_value(rule, "WKST", "MO")))
        if week_start is None or any(day not in WEEKDAYS for day in days):
            raise ValidationError(_("В правиле повторения указан неизвестный день недели."))
        weekdays = [WEEKDAYS[day] for day in days]
        if start.weekday() not in weekdays:
            raise ValidationError(_("Дата начала серии должна совпадать с одним из дней повторения."))

    month_days = None
    if freq == MONTHLY and "BYDAY" in rule:
        weekdays = monthly_weekdays(rule, start)
    elif freq == MONTHLY:
        month_days = rule.get("BYMONTHDAY", [start.day])
        if any(not isinstance(day, int) or day == 0 or abs(day) > 31 for day in month_days):
            raise ValidationError(_("Укажите числа месяца от 1 до 31 или от −31 до −1 с конца месяца."))
        days_in_month = monthrange(start.year, start.month)[1]
        if start.day not in month_days and start.day - days_in_month - 1 not in month_days:
            raise ValidationError(_("Дата начала серии должна совпадать с одним из чисел повторения."))

    recurrence = rrule(
        freq, dtstart=datetime.combine(start, time.min), interval=interval, count=count,
        until=datetime.combine(until, time.min) if until is not None else None,
        byweekday=weekdays, wkst=week_start, bymonthday=month_days,
    )
    dates = [occurrence.date() for occurrence in islice(recurrence, limit + 1)]
    if len(dates) > limit:
        raise ValidationError(_("Суммарное число событий с повторениями должно быть не больше 1000."))
    if count is not None and len(dates) != count:
        raise ValidationError(_("Одно из повторений выходит за диапазон дат."))
    return dates


def excluded_dates(event):
    values = event.get("EXDATE", [])
    groups = values if isinstance(values, list) else [values]
    excluded = {value.dt for group in groups for value in group.dts}
    if any(type(value) is not date for value in excluded):
        raise ValidationError(_("Исключения серии на весь день должны быть указаны датами."))
    return excluded
