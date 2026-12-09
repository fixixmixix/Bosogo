from datetime import date, datetime, time
from itertools import islice

from dateutil.rrule import DAILY, WEEKLY, rrule
from django.core.exceptions import ValidationError


FREQUENCIES = {"DAILY": DAILY, "WEEKLY": WEEKLY}
WEEKDAYS = {name: day for day, name in enumerate(("MO", "TU", "WE", "TH", "FR", "SA", "SU"))}
RULE_FIELDS = {"FREQ", "INTERVAL", "COUNT", "UNTIL", "BYDAY", "WKST"}


def rule_value(rule, field, default=None):
    values = rule.get(field, [default])
    if len(values) != 1:
        raise ValidationError("Правило повторения содержит несколько значений одного параметра.")
    return values[0]


def expanded_dates(event, start, limit):
    rule = event["RRULE"]
    if not hasattr(rule, "keys") or set(rule) - RULE_FIELDS:
        raise ValidationError("Правило повторения содержит неподдерживаемые параметры.")
    freq = FREQUENCIES.get(str(rule_value(rule, "FREQ")))
    interval = rule_value(rule, "INTERVAL", 1)
    count = rule_value(rule, "COUNT")
    until = rule_value(rule, "UNTIL")
    if freq is None or not 1 <= interval <= 366:
        raise ValidationError("Допустимы ежедневные и еженедельные повторения с интервалом от 1 до 366.")
    if (count is None) == (until is None):
        raise ValidationError("Для серии укажите либо число повторений, либо дату окончания.")
    if count is not None and not 1 <= count <= limit:
        raise ValidationError("Суммарное число событий с повторениями должно быть не больше 1000.")
    if until is not None and (type(until) is not date or until < start):
        raise ValidationError("Дата окончания серии должна быть не раньше её начала.")

    days = rule.get("BYDAY", [tuple(WEEKDAYS)[start.weekday()]])
    week_start = WEEKDAYS.get(str(rule_value(rule, "WKST", "MO")))
    if week_start is None or any(day not in WEEKDAYS for day in days):
        raise ValidationError("В правиле повторения указан неизвестный день недели.")
    weekdays = [WEEKDAYS[day] for day in days]
    if start.weekday() not in weekdays:
        raise ValidationError("Дата начала серии должна совпадать с одним из дней повторения.")
    if freq == DAILY and ("BYDAY" in rule or "WKST" in rule):
        raise ValidationError("Дни недели можно выбирать только для еженедельных повторений.")
    recurrence = rrule(
        freq, dtstart=datetime.combine(start, time.min), interval=interval, count=count,
        until=datetime.combine(until, time.min) if until is not None else None,
        byweekday=weekdays if freq == WEEKLY else None, wkst=week_start,
    )
    dates = [occurrence.date() for occurrence in islice(recurrence, limit + 1)]
    if len(dates) > limit:
        raise ValidationError("Суммарное число событий с повторениями должно быть не больше 1000.")
    if count is not None and len(dates) != count:
        raise ValidationError("Одно из повторений выходит за диапазон дат.")
    return dates


def excluded_dates(event):
    values = event.get("EXDATE", [])
    groups = values if isinstance(values, list) else [values]
    excluded = {value.dt for group in groups for value in group.dts}
    if any(type(value) is not date for value in excluded):
        raise ValidationError("Исключения серии на весь день должны быть указаны датами.")
    return excluded
