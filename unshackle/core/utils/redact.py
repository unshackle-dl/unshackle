"""Helpers for masking secrets in text destined for logs or API responses."""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import overload
from urllib.parse import urlsplit, urlunsplit

REDACTED = "***"

# user:pass@ userinfo embedded in any URL (proxy URLs, remote server URLs)
URL_USERINFO_RE = re.compile(r"(?<=://)[^/@]+@")

# secret-bearing query parameters in URLs that end up in free text; the affixes catch
# access_token=, client_secret=, api-key= - "_" is a word character, so \b alone misses them
SENSITIVE_QUERY_PARAM_RE = re.compile(
    r"(?i)(?<![\w-])([\w-]*(?:password|passwd|pwd|token|api[_-]?key|secret)[\w-]*|auth)=([^&#\s\"']+)"
)


CONTENT_KEY_RE = re.compile(
    r"(?i)(--key\W+(?:[\da-f]{32}|\d+):|key_id=[\da-f]{32}:key=|hex string for key: )[^\s,:;'\"\\]+"
    r"|(?<![\da-f])([\da-f]{32}:)[\da-f]{32}(?![\da-f])"
    r"|(?<![\da-f])[\da-f]+(?=,label=\d+:key_id=)"
)


@overload
def mask_content_keys(text: str) -> str: ...
@overload
def mask_content_keys(text: None) -> None: ...
def mask_content_keys(text: str | None) -> str | None:
    """Mask the content keys of mp4decrypt and shaka-packager arguments and of each KID:KEY; the KID stays.

    For text that leaves this machine: the console and the logs of a CLI run keep the content key of a decrypt error.
    A key of any length counts in a tool argument, and so does the end of a content key before the next label, because a
    log limit and ``tool_reason`` can cut it.
    """
    if not isinstance(text, str) or not text:
        return text
    return CONTENT_KEY_RE.sub(rf"\1\2{REDACTED}", text)


def redact_text(text: str | None, secrets: Iterable[str] = ()) -> str | None:
    """
    Mask URL userinfo, secret-bearing query parameters, and any known secret
    strings inside a free-text value before unshackle logs or serializes it.
    """
    if not isinstance(text, str) or not text:
        return text
    text = URL_USERINFO_RE.sub(f"{REDACTED}@", text)
    text = SENSITIVE_QUERY_PARAM_RE.sub(rf"\1={REDACTED}", text)
    # longest first so substrings don't survive partial replacement
    for secret in sorted({s for s in secrets if isinstance(s, str) and s}, key=len, reverse=True):
        text = text.replace(secret, REDACTED)
    return text


PROXY_USERINFO_RE = re.compile(r"(^|://)[^:/@]+(?::[^/@]*)?@")
PROXY_HOST_RE = re.compile(r"(://(?:[^/@]*@)?)(\[[^\]]+\]|[^:/?#]+)")


def mask_proxy(uri: str, mask_host: bool = False, allow_debug: bool = True) -> str:
    """Replace proxy userinfo with ``xxxxx:xxxxx@host`` for console display.

    ``mask_host`` also replaces the hostname and keeps the scheme and the port, for
    a user-supplied proxy whose hostname identifies the account on its own.
    The full URI passes through while DEBUG logging is active (``-d``), so a debug
    run keeps the complete proxy URI and a normal run never shows the credentials.
    Pass ``allow_debug=False`` where the output can reach more than the operator's
    own terminal, such as ``serve`` logs and the dashboard, so that debug mode does
    not widen the exposure.
    """
    if not isinstance(uri, str) or not uri:
        return uri
    if allow_debug and logging.getLogger().getEffectiveLevel() <= logging.DEBUG:
        return uri
    uri = PROXY_USERINFO_RE.sub(r"\1xxxxx:xxxxx@", uri)
    if mask_host:
        uri = PROXY_HOST_RE.sub(r"\1xxxxx", uri)
    return uri


def safe_display_url(url: str) -> str:
    """Rebuild a URL from its scheme/host/port/path only, so unshackle can never log the userinfo."""
    parts = urlsplit(url)
    netloc = parts.hostname or ""
    if parts.port:
        netloc += f":{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def path_bases() -> list[tuple[str, str]]:
    """Local base directories to remove from logged paths, longest-first.

    Anchors everything left of the unshackle install/root (and the venv / home dir) so an
    absolute path like ``/home/me/Projects/unshackle-live/temp`` logs as ``<unshackle>/temp``,
    hiding the username and machine layout on both Linux and Windows.
    """
    candidates: list[tuple[str, str]] = []
    try:
        # redact.py lives at <root>/unshackle/core/utils/redact.py -> parents[3] == project/install root
        candidates.append((str(Path(__file__).resolve().parents[3]), "<unshackle>"))
    except (OSError, IndexError):
        pass
    for raw in (getattr(sys, "prefix", ""), getattr(sys, "base_prefix", "")):
        if raw:
            candidates.append((str(Path(raw)), "<venv>"))
    try:
        candidates.append((str(Path.home()), "~"))
    except (OSError, RuntimeError):
        pass

    bases: list[tuple[str, str]] = []
    seen: set[str] = set()
    for base, token in candidates:
        # cover both separator conventions (a path may be logged with / even on Windows)
        for variant in (base, base.replace("\\", "/"), base.replace("/", "\\")):
            if variant and variant not in seen:
                seen.add(variant)
                bases.append((variant, token))
    bases.sort(key=lambda item: len(item[0]), reverse=True)
    return bases


PATH_BASES = path_bases()


def path_redaction_enabled() -> bool:
    """Path-prefix redaction is on unless ``config.redact_paths`` is explicitly False."""
    try:
        from unshackle.core.config import config  # lazy: config doesn't import redact, so no cycle

        return bool(getattr(config, "redact_paths", True))
    except (ImportError, AttributeError):
        return True


@overload
def redact_path(text: str) -> str: ...
@overload
def redact_path(text: None) -> None: ...
def redact_path(text: str | None) -> str | None:
    """Replace local base-directory prefixes (install root, venv, home) in ``text`` with tokens.

    Idempotent and cheap. It touches only the strings that contain a known base dir, so URLs
    and relative paths pass through unchanged. Disabled by ``config.redact_paths: false``.
    """
    if not isinstance(text, str) or not text or not path_redaction_enabled():
        return text
    for base, token in PATH_BASES:
        if base in text:
            text = text.replace(base, token)
    return text


# any http(s) URL embedded in free text (content/manifest/segment/api locations)
URL_RE = re.compile(r"https?://[^\s\"'<>\\]+", re.IGNORECASE)
# a plausible file extension to preserve (e.g. .mpd, .m3u8, .mp4, .m4s, .vtt)
EXT_RE = re.compile(r"^\.[A-Za-z0-9]{1,5}$")


def collapse_url(match: re.Match[str]) -> str:
    url = match.group(0)
    try:
        suffix = Path(urlsplit(url).path).suffix
    except Exception:
        suffix = ""
    if not EXT_RE.match(suffix):
        suffix = ""
    return f"redacted{suffix}"


def redact_url(text: str | None) -> str | None:
    """Collapse every http(s) URL in ``text`` to ``redacted[.ext]``.

    Hides media/CDN/manifest/segment/api locations (host + path + query) from shareable debug
    logs while keeping the file extension so the manifest/segment type stays visible
    (e.g. ``redacted.mpd``). Non-URL strings pass through unchanged.
    """
    if not isinstance(text, str) or not text:
        return text
    return URL_RE.sub(collapse_url, text)


def redact_all(text: str | None) -> str | None:
    """Full redaction for logged strings: secrets, then URLs, then local path prefixes."""
    return redact_path(redact_url(redact_text(text)))


def redact_secrets(text: str | None) -> str | None:
    """Redact text that goes back to the caller: secrets, content keys and local path prefixes only.

    URLs stay readable. The caller supplied the URL that failed, or already holds it, so a
    collapsed URL hides nothing from them. It only removes the useful part of a message like
    ``404 Not Found: <url>``. Use ``redact_all`` for a debug log file that other people read.
    """
    return redact_path(mask_content_keys(redact_text(text)))
