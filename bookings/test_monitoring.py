from io import StringIO
from unittest.mock import patch

from django.core.management import CommandError, call_command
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
    path("healthz", unavailable, name="health"),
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
        self.assertEqual(events[1]["tags"]["route"], "health")
        self.assertFalse(sdk.call_args.kwargs["send_default_pii"])

    @patch("config.monitoring.sentry_sdk.Client")
    def test_synthetic_alert_uses_real_http_tags_and_separate_group(self, sdk):
        sentry = sdk.return_value
        sentry.capture_event.return_value = "synthetic-event-id"
        self.assertEqual(self.client.get("/healthz").status_code, 503)
        live = sentry.capture_event.call_args.args[0]

        output = StringIO()
        call_command("send_web_alert_test", stdout=output)
        synthetic = sentry.capture_event.call_args.args[0]
        self.assertEqual(synthetic["tags"], {**live["tags"], "synthetic": "true"})
        self.assertNotEqual(synthetic["fingerprint"], live["fingerprint"])
        self.assertIn("synthetic-event-id", output.getvalue())
        sentry.flush.assert_called_once_with(timeout=5)

        call_command("send_web_alert_test", "--status", "500", stdout=StringIO())
        self.assertEqual(sentry.capture_event.call_args.args[0]["tags"]["status"], "500")

    @patch("config.monitoring.sentry_sdk.Client")
    def test_synthetic_alert_fails_when_sentry_does_not_queue_event(self, sdk):
        sdk.return_value.capture_event.return_value = None
        with self.assertRaisesMessage(CommandError, "Sentry did not queue the test event."):
            call_command("send_web_alert_test", stdout=StringIO())
        sdk.return_value.flush.assert_not_called()

    @override_settings(BOSOGO_WEB_SENTRY_DSN="")
    @patch("config.monitoring.sentry_sdk.Client")
    def test_without_dsn_web_errors_still_return_their_status(self, sdk):
        self.assertEqual(self.client.get("/healthz").status_code, 503)
        sdk.assert_not_called()
