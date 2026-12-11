from django import template
from django.utils.translation import get_language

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


DEMO_SAUNA = "Демо-баня "


def guest_resource_name(name):
    """Name of a sauna or transfer as guests see it: the demo's "Демо-баня S1" becomes "Баня · S1" in the guest's language."""
    from django.utils.translation import gettext

    if name.startswith(DEMO_SAUNA):
        return f"{gettext('Баня')} · {name.removeprefix(DEMO_SAUNA)}"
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
