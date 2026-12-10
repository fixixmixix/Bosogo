import socket
from unittest.mock import patch

from django.test import SimpleTestCase

from .calendar_network import CalendarDownloadError, calendar_endpoint, download_calendar


class CalendarNetworkTests(SimpleTestCase):
    def test_rejects_urls_that_are_not_direct_https_requests(self):
        for url in (
            "http://calendar.example.test/busy.ics", "https://calendar.example.test:8443/busy.ics",
            "https://calendar.example.test//other.example.test/busy.ics", "https://127.0.0.1/busy.ics",
            "https://someone@calendar.example.test/busy.ics", "https://calendar.example.test/busy.ics#ignored",
        ):
            with self.subTest(url=url), self.assertRaises(CalendarDownloadError):
                calendar_endpoint(url)

    @patch("bookings.calendar_network.HTTPSConnectionPool")
    @patch("bookings.calendar_network.socket.getaddrinfo", return_value=[
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 443, 0, 0)),
    ])
    def test_rejects_mixed_public_and_private_dns_answers(self, lookup, pool):
        with self.assertRaises(CalendarDownloadError):
            download_calendar("https://calendar.example.test/busy.ics")
        lookup.assert_called_once_with("calendar.example.test", 443, type=socket.SOCK_STREAM)
        pool.assert_not_called()

    @patch("bookings.calendar_network.resolve_public_address", return_value="93.184.216.34")
    @patch("bookings.calendar_network.HTTPSConnectionPool")
    def test_pins_the_connection_and_does_not_follow_redirects(self, pool, _lookup):
        request = pool.return_value.__enter__.return_value.urlopen
        response = request.return_value
        response.status = 200
        response.headers = {}
        response.read1.side_effect = [b"calendar", b""]
        self.assertEqual(download_calendar("https://calendar.example.test/busy.ics?key=demo"), b"calendar")
        self.assertEqual(pool.call_args.args, ("93.184.216.34",))
        self.assertEqual(pool.call_args.kwargs["assert_hostname"], "calendar.example.test")
        self.assertEqual(pool.call_args.kwargs["server_hostname"], "calendar.example.test")
        self.assertEqual(request.call_args.args, ("GET", "/busy.ics?key=demo"))
        self.assertEqual(request.call_args.kwargs["headers"]["Host"], "calendar.example.test")
        self.assertFalse(request.call_args.kwargs["redirect"])
        self.assertFalse(request.call_args.kwargs["retries"])
        response.close.assert_called_once()

        response.status = 302
        response.headers = {"Location": "http://127.0.0.1/"}
        response.read1.reset_mock()
        with self.assertRaises(CalendarDownloadError):
            download_calendar("https://calendar.example.test/busy.ics")
        response.read1.assert_not_called()
