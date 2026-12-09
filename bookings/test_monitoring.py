from unittest.mock import patch

from django.http import Http404, HttpResponse
from django.test import Client, SimpleTestCase, override_settings
from django.urls import path


def failure(request, reference):
    raise RuntimeError(f"private {reference} {request.POST.get('guest_phone')}")


def unavailable(request):
    return HttpResponse("unavailable", status=503)


def absent(request):
    raise Http404


urlpatterns = [
    path("receipt/<slug:reference>/", failure, name="test_receipt"),
    path("healthz", unavailable, name="test_health"),
    path("absent/", absent, name="test_absent"),
]


@override_settings(
    ROOT_URLCONF=__name__,
    MIDDLEWARE=["config.monitoring.WebErrorMonitoring"],
    BOSOGO_WEB_SENTRY_DSN="https://public@example.org/1",
)
class WebMonitoringTests(SimpleTestCase):
    @patch("config.monitoring.sentry_sdk.Client")
    def test_reports_web_errors_without_request_or_exception_values(self, sdk):
        browser = Client(raise_request_exception=False)
        browser.cookies["sessionid"] = "private-cookie"
        response = browser.post(
            "/receipt/private-reference/?token=private-query", {"guest_phone": "private-phone"},
        )
        self.assertEqual(response.status_code, 500)
        self.assertEqual(browser.get("/healthz").status_code, 503)
        self.assertEqual(browser.get("/absent/").status_code, 404)
        events = [call.args[0] for call in sdk.return_value.capture_event.call_args_list]
        self.assertEqual([event["tags"]["status"] for event in events], ["500", "503"])
        self.assertEqual(events[0]["tags"]["route"], "test_receipt")
        self.assertEqual(events[0]["exception"]["values"][0]["type"], "RuntimeError")
        self.assertNotIn("private-", repr(events))
        self.assertEqual(events[1]["tags"]["route"], "test_health")
        self.assertFalse(sdk.call_args.kwargs["send_default_pii"])

    @override_settings(BOSOGO_WEB_SENTRY_DSN="")
    @patch("config.monitoring.sentry_sdk.Client")
    def test_without_dsn_web_errors_still_return_their_status(self, sdk):
        self.assertEqual(self.client.get("/healthz").status_code, 503)
        sdk.assert_not_called()
