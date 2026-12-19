"""HTTP calls to a model server that runs on this computer.

Python's urllib sends *every* request through the proxy named in HTTP_PROXY / https_proxy or in the
Windows "Proxy" settings (VPN, company proxy, some antivirus). A proxy cannot reach 127.0.0.1 - that
address means "the machine the proxy is on" - so the call fails and the page says "AI model not
running" although llama-server is up. Calls to this computer (or a private network address) therefore
skip the proxy; everything else (Google) keeps using it.
"""
from __future__ import annotations

import ipaddress
import urllib.parse
import urllib.request

_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def is_local(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if host in ("localhost", "") or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


def urlopen(req, timeout=None):
    """urllib.request.urlopen, but straight to the server (no proxy) when it is on this computer / LAN."""
    url = req if isinstance(req, str) else req.full_url
    if is_local(url):
        return _DIRECT.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)
