import re

from django import template
from django.utils import timezone
from django.utils.translation import get_language, gettext

register = template.Library()


@register.filter
def datecase(value):
    """Lower-case a formatted date for Russian and Kyrgyz ("14 декабря", "14-декабрь"), keep English as is."""
    return value if (get_language() or "").startswith("en") else str(value).lower()


@register.filter
def demo_text(value):
    """Translate the demo cabin's name, place and description; leave every owner's own text as it is."""
    from django.utils.translation import gettext

    from ..management.commands.seed_demo import DEMO_COTTAGE

    return gettext(value) if value in DEMO_COTTAGE.values() else value


SAUNA_NUMBER = re.compile(r"(?:Демо-баня|Баня) (S[0-9]+)")


def sauna_label(name):
    """The short label of a numbered sauna ("Баня S1" -> "S1"); None for any name the owner wrote freely."""
    match = SAUNA_NUMBER.fullmatch(name)
    return match[1] if match else None


def guest_resource_name(name):
    """Name of a sauna or transfer as guests see it: "Баня S1" becomes "Баня · S1" in the guest's language."""
    from django.utils.translation import gettext

    label = sauna_label(name)
    if label is not None:
        return f"{gettext('Баня')} · {label}"
    return name


register.filter("resource_name", guest_resource_name)


@register.filter
def money(value):
    """Group thousands the way the price estimate in the browser does: "19 500" in Russian and Kyrgyz, "19,500" in English."""
    try:
        grouped = f"{int(value):,}"
    except (TypeError, ValueError):
        return value
    return grouped if (get_language() or "").startswith("en") else grouped.replace(",", "\xa0")


@register.filter
def whatsapp_number(phone):
    """Digits for a wa.me link; a local Kyrgyz number (0700 123 456 or 700 123 456) gets the 996 code."""
    text = str(phone or "").strip()
    digits = "".join(ch for ch in text if ch.isdigit())
    if text.startswith("+"):
        return digits if len(digits) >= 10 else ""
    if len(digits) == 10 and digits.startswith("0"):
        return "996" + digits[1:]
    if len(digits) == 9:
        return "996" + digits
    return digits if len(digits) >= 10 else ""


@register.filter
def time_left(moment):
    """Short time until a moment: "2 ч 15 мин", "40 мин", "3 дн 4 ч"; empty once it has passed."""
    minutes = int((moment - timezone.now()).total_seconds() // 60)
    if minutes < 1:
        return ""
    days, rest = divmod(minutes, 24 * 60)
    hours, minutes = divmod(rest, 60)
    if days:
        return gettext("%(days)s дн %(hours)s ч") % {"days": days, "hours": hours}
    if hours:
        return gettext("%(hours)s ч %(minutes)s мин") % {"hours": hours, "minutes": minutes}
    return gettext("%(minutes)s мин") % {"minutes": minutes}
