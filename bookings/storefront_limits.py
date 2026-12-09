import math
from datetime import timedelta
from ipaddress import IPv6Address, ip_address, ip_network

from django.conf import settings
from django.db import connection
from django.utils import timezone
from django.utils.crypto import salted_hmac

from .models import StorefrontAttempt


def parse_address(value):
    try:
        address = ip_address(value.strip())
    except ValueError:
        return None
    if isinstance(address, IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def client_address(meta):
    address = parse_address(meta.get("REMOTE_ADDR", ""))
    proxies = settings.BOSOGO_TRUSTED_PROXY_NETWORKS
    if address is None or not any(address in network for network in proxies):
        return address

    forwarded = meta.get("HTTP_X_FORWARDED_FOR", "")
    if not forwarded or len(forwarded) > 1024:
        return address
    for value in reversed(forwarded.split(",")):
        hop = parse_address(value)
        if hop is None:
            return address
        if not any(hop in network for network in proxies):
            return hop
    return address


def consume_storefront_attempt(request):
    """Return seconds until the next window if the current quota is exhausted."""
    address = client_address(request.META)
    if isinstance(address, IPv6Address):
        address = ip_network((int(address), 64), strict=False).network_address
    now = timezone.now()
    window = now.replace(second=0, microsecond=0)
    key = salted_hmac("bosogo.storefront-attempt", f"{window.isoformat()}:{address}", algorithm="sha256").hexdigest()
    table = connection.ops.quote_name(StorefrontAttempt._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            INSERT INTO {table} (window_start, network_key, attempts)
            VALUES (%s, %s, 1)
            ON CONFLICT (window_start, network_key)
            DO UPDATE SET attempts = {table}.attempts + 1
            WHERE {table}.attempts < %s
            RETURNING attempts
            """,
            [window, key, settings.BOSOGO_STOREFRONT_POSTS_PER_MINUTE],
        )
        accepted = cursor.fetchone() is not None
    if accepted:
        return None
    return max(1, math.ceil((window + timedelta(minutes=1) - timezone.now()).total_seconds()))
