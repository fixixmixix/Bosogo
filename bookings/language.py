from django.conf import settings
from django.utils import translation

# Guests can read the storefront, the reservation page and the passport in Russian, Kyrgyz or
# English. The owner cabinet is in Russian or Kyrgyz. Everything else (admin, feeds) stays in
# the default language. The language cookie is shared by the whole site, so an English choice
# made on the storefront shows the cabinet in Russian.
GUEST_PREFIXES = ("/cottages/", "/reservation/", "/passport/")
OWNER_PREFIX = "/owner/"
OWNER_LANGUAGE_CODES = ("ru", "ky")


class GuestLanguageMiddleware:
    """Keep each part of the site to its own languages. Place after LocaleMiddleware."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path_info
        if path.startswith(GUEST_PREFIXES):
            pass
        elif path.startswith(OWNER_PREFIX) and translation.get_language() in OWNER_LANGUAGE_CODES:
            pass
        else:
            translation.activate(settings.LANGUAGE_CODE)
            request.LANGUAGE_CODE = settings.LANGUAGE_CODE
        return self.get_response(request)


# Code, short label and full name for the language switch. Each name is written in its own
# language so a reader finds theirs whatever the page is in now.
GUEST_LANGUAGES = (("ru", "РУ", "Русский"), ("ky", "КЫ", "Кыргызча"), ("en", "EN", "English"))
OWNER_LANGUAGES = tuple(language for language in GUEST_LANGUAGES if language[0] in OWNER_LANGUAGE_CODES)


def guest_languages(request):
    return {"guest_languages": GUEST_LANGUAGES, "owner_languages": OWNER_LANGUAGES}
