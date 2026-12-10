from django.utils.translation import gettext_lazy as _

# Photos of one A-frame cabin from a single shoot by Clay Banks (Unsplash License),
# served from our own static files. Used only on the demo storefront.
DEMO_GALLERY = (
    {"name": "exterior", "caption": _("Домик"), "alt": _("Тёмный A-frame домик в осеннем лесу на закате")},
    {"name": "living", "caption": _("Гостиная"), "alt": _("Гостиная с диваном и панорамными окнами в лес")},
    {"name": "dining", "caption": _("Обеденная зона"), "alt": _("Обеденный стол у высоких окон с видом на лес")},
    {"name": "loft", "caption": _("Вид со второго яруса"), "alt": _("Гостиная и обеденная зона, вид сверху со второго яруса")},
    {"name": "firepit", "caption": _("Терраса и костровище"), "alt": _("Терраса домика и костровище с креслами вечером")},
)


def demo_gallery():
    return [
        {**slide, "large": f"bookings/cabin/{slide['name']}-1600.jpg", "small": f"bookings/cabin/{slide['name']}-900.webp"}
        for slide in DEMO_GALLERY
    ]
