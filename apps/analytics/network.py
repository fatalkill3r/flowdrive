"""Optional network diagnostics. Forwarded values require explicitly trusted proxy hops."""

import ipaddress
import re

from django.conf import settings
from django.utils import timezone

from .models import NetworkPolicy, NetworkSample


def network_info(request):
    try:
        peer = ipaddress.ip_address(request.META.get("REMOTE_ADDR", ""))
        proxies = tuple(
            ipaddress.ip_network(value, strict=False)
            for value in settings.ANALYTICS_TRUSTED_PROXIES
        )
        trusted = any(peer in net for net in proxies)
        country = ""
        if trusted and settings.ANALYTICS_COUNTRY_HEADER:
            code = request.headers.get(settings.ANALYTICS_COUNTRY_HEADER, "")
            if re.fullmatch("[A-Z]{2}", code):
                country = code
        if trusted:
            forwarded = request.headers.get("X-Forwarded-For", "").split(",")
            for hop in reversed(forwarded):
                if not any(peer in net for net in proxies):
                    break
                peer = ipaddress.ip_address(hop.strip())
        return (
            str(peer)
            if peer.is_global and not any(peer in net for net in proxies)
            else None
        ), country
    except ValueError:
        return None, ""


def sample(address, kind, clip=None, actor=None):
    if address and NetworkPolicy.objects.filter(pk=1, enabled=True).exists():
        NetworkSample.objects.create(
            address=address, kind=kind, clip=clip, actor=actor, at=timezone.now()
        )
