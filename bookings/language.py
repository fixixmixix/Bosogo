from django.conf import settings
from django.utils import translation

# Only these pages are translated into Kyrgyz. The owner cabinet, login and admin
# stay in Russian even when the guest switched the storefront to Kyrgyz, because the
# language cookie is shared by the whole site.
GUEST_PREFIXES = ("/cottages/", "/reservation/", "/passport/")


class GuestLanguageMiddleware:
    """Keep the default language outside the guest pages. Place after LocaleMiddleware."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.path_info.startswith(GUEST_PREFIXES):
            translation.activate(settings.LANGUAGE_CODE)
            request.LANGUAGE_CODE = settings.LANGUAGE_CODE
        return self.get_response(request)
