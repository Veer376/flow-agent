"""Attach the local API key only to the configured loopback service."""

import os
import re
import urllib.request
from urllib.parse import urlsplit


def open_url(request, *, timeout, opener=None):
    """Use the service key for local requests. Keep media CDNs unauthenticated."""
    url = request if isinstance(request, str) else request.full_url
    parts = urlsplit(url)
    port = os.environ.get("OPENAI_API_PORT", "8001")
    local = (parts.scheme == "http" and parts.netloc in (f"127.0.0.1:{port}", f"localhost:{port}")
             and re.fullmatch("[0-9]{1,5}", port) and parts.path.startswith(("/v1/", "/download/")))
    if local:
        key = os.environ.get("SERVER_API_KEY") or os.environ.get("FLOW_TAKES_KEY")
        if key:
            if isinstance(request, str):
                request = urllib.request.Request(request)
            request.add_unredirected_header("Authorization", "Bearer " + key)
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    return (opener.open if opener else urllib.request.urlopen)(request, timeout=timeout)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None
