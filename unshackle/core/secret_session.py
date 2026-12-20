"""Keep the API key header and the request body of a client on the host that the user configured.

A secret in the URL itself is not covered: the server writes the URL of a redirect.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from urllib.parse import urlsplit

import requests
from requests.sessions import SessionRedirectMixin
from requests.utils import default_headers

# requests sets Cookie and Proxy-Authorization again for the new host before rebuild_auth
KEPT_HEADERS = {*map(str.lower, default_headers()), "cookie", "proxy-authorization"}


def origin(url: str) -> str:
    """The scheme, host and port of ``url``, with no userinfo, path or query."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}"


def is_other_host(old_url: str, new_url: str) -> bool:
    """True where requests drops ``Authorization``: the host, port or scheme differs, and it is no plain https upgrade."""
    try:
        return SessionRedirectMixin().should_strip_auth(old_url, new_url)
    except ValueError:
        return True


def changed_host(response: requests.Response) -> bool:
    """Whether a redirect took the request to another host, so the request arrived with no API key."""
    return any(is_other_host(str(hop.url), str(response.url)) for hop in response.history)


class RedirectRefused(requests.RequestException):
    """A redirect to another host would take the API key or the request body with it."""

    def __init__(self, old_url: str, new_url: str) -> None:
        super().__init__(f"Refused a redirect to another host, from {origin(old_url)} to {origin(new_url)}")


class SecretSession(requests.Session):
    """On a redirect to another host, send only the standard headers, and refuse to send a body again.

    Any header that a client adds can hold its API key, so none of them follows.
    """

    def rebuild_auth(self, prepared_request: requests.PreparedRequest, response: requests.Response) -> None:
        old_url, new_url = str(response.request.url), str(prepared_request.url)
        if is_other_host(old_url, new_url):
            if prepared_request.body:
                raise RedirectRefused(old_url, new_url)
            for name in [name for name in prepared_request.headers if name.lower() not in KEPT_HEADERS]:
                del prepared_request.headers[name]
        super().rebuild_auth(prepared_request, response)

    def resolve_redirects(self, *args: Any, **kwargs: Any) -> Iterator[Any]:
        """Skip the preview that requests makes for ``Response.next``, or a call that follows no redirect gets the refusal."""
        return iter(()) if kwargs.get("yield_requests") else super().resolve_redirects(*args, **kwargs)
