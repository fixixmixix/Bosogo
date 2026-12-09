import logging
from traceback import walk_tb

import sentry_sdk
from django.conf import settings
from django.utils.deprecation import MiddlewareMixin


logger = logging.getLogger(__name__)


def web_sentry_client():
    if not settings.BOSOGO_WEB_SENTRY_DSN:
        return None
    return sentry_sdk.Client(
        dsn=settings.BOSOGO_WEB_SENTRY_DSN, default_integrations=False,
        auto_enabling_integrations=False, send_default_pii=False, server_name="bosogo-web",
    )


def web_error_event(route, status, exception=None):
    status = str(status)
    event = {"level": "error", "tags": {"service": "web", "route": route, "status": status}}
    if exception is None:
        event["message"] = f"BosoGo web returned HTTP {status}"
        event["fingerprint"] = ["web-status", route, status]
    else:
        frames = []
        for frame, line in walk_tb(exception.__traceback__):
            module = frame.f_globals.get("__name__", "")
            if module.startswith(("bookings.", "config.")):
                frames.append({"module": module, "function": frame.f_code.co_name, "lineno": line})
        value = {"type": type(exception).__name__}
        if frames:
            value["stacktrace"] = {"frames": frames}
        event["exception"] = {"values": [value]}
        event["fingerprint"] = ["web-exception", route, value["type"]]
    return event


class WebErrorMonitoring(MiddlewareMixin):
    def __init__(self, get_response):
        super().__init__(get_response)
        self.client = web_sentry_client()

    def process_exception(self, request, exception):
        if self.client is not None:
            request._bosogo_web_exception = exception

    def process_response(self, request, response):
        if self.client is None or response.status_code < 500:
            return response
        route = request.resolver_match.view_name if request.resolver_match else "unresolved"
        exception = getattr(request, "_bosogo_web_exception", None)
        try:
            self.client.capture_event(web_error_event(route, response.status_code, exception))
        except Exception:
            logger.warning("Could not report a BosoGo web error to Sentry.")
        return response
