from django.utils.translation import gettext_lazy as _
import re
import socket
from ipaddress import ip_address, ip_network
from ssl import create_default_context
from time import monotonic
from urllib.parse import urlsplit

from urllib3 import HTTPSConnectionPool, Timeout
from urllib3.exceptions import HTTPError


MAX_FILE_BYTES = 1024 * 1024
SYNC_INTERVAL_MINUTES = 30
IPV6_UNICAST = ip_network("2000::/3")
IPV6_6TO4 = ip_network("2002::/16")
HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z", re.ASCII)


class CalendarDownloadError(ValueError):
    pass


def calendar_endpoint(url):
    try:
        if any(character.isspace() or ord(character) < 32 or character == "\x7f" for character in url) or "\\" in url:
            raise ValueError
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https" or parsed.username is not None or "#" in url or parsed.path.startswith("//")
            or parsed.port not in (None, 443) or not parsed.hostname
        ):
            raise ValueError
        host = parsed.hostname.rstrip(".").encode("idna").decode("ascii")
        labels = host.lower().split(".")
        if len(labels) < 2 or not any(character.isalpha() for character in labels[-1]) or not all(
            HOST_LABEL.fullmatch(label) for label in labels
        ):
            raise ValueError
    except (ValueError, UnicodeError) as error:
        raise CalendarDownloadError(_("Укажите прямую HTTPS-ссылку на внешний календарь.")) from error
    target = parsed.path or "/"
    if parsed.query:
        target += "?" + parsed.query
    return host, target


def resolve_public_address(host):
    try:
        addresses = [ip_address(item[4][0]) for item in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]
    except (OSError, ValueError) as error:
        raise CalendarDownloadError(_("Не удалось найти адрес календаря.")) from error
    if not addresses or any(
        not address.is_global or address.is_multicast or address.is_reserved
        or (address.version == 6 and (address not in IPV6_UNICAST or address in IPV6_6TO4))
        for address in addresses
    ):
        raise CalendarDownloadError(_("Источник должен иметь общедоступный сетевой адрес."))
    return str(min(addresses, key=lambda address: address.version))


def download_calendar(url):
    host, target = calendar_endpoint(url)
    address = resolve_public_address(host)
    try:
        with HTTPSConnectionPool(
            address, port=443, server_hostname=host, assert_hostname=host, ssl_context=create_default_context(),
        ) as pool:
            response = pool.urlopen(
                "GET", target, assert_same_host=False, redirect=False, retries=False,
                timeout=Timeout(connect=3, read=5), preload_content=False,
                headers={"Host": host, "Accept": "text/calendar, */*", "Accept-Encoding": "identity"},
            )
            try:
                if response.status != 200 or response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise CalendarDownloadError(_("Нужна прямая ссылка на файл без перенаправления или сжатия."))
                length = response.headers.get("Content-Length")
                if length is not None and int(length) > MAX_FILE_BYTES:
                    raise CalendarDownloadError(_("Размер файла должен быть не больше 1 МБ."))
                deadline = monotonic() + 10
                body = bytearray()
                while chunk := response.read1(65536, decode_content=False):
                    body.extend(chunk)
                    if len(body) > MAX_FILE_BYTES:
                        raise CalendarDownloadError(_("Размер файла должен быть не больше 1 МБ."))
                    if monotonic() > deadline:
                        raise CalendarDownloadError(_("Источник слишком долго передаёт файл."))
                return bytes(body)
            finally:
                response.close()
    except CalendarDownloadError:
        raise
    except (HTTPError, OSError, ValueError) as error:
        raise CalendarDownloadError(_("Не удалось скачать файл календаря по HTTPS.")) from error
