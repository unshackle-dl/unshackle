"""Transport compression: the response middleware, the codecs both sides share, and the inflate cap."""

from __future__ import annotations

import asyncio
import gzip
import importlib
import zlib
from collections.abc import Callable, Iterable
from typing import Any

import brotli
from aiohttp import web

zstd: Any
try:
    zstd = importlib.import_module("compression.zstd")
except ImportError:
    zstd = None

# Cap the inflated size of a peer-supplied compressed blob (cookies, session cache,
# serialized manifests) so a tiny payload cannot expand without bound (zip-bomb DoS).
MAX_INFLATE_BYTES = 64 * 1024 * 1024  # 64 MiB
COMPRESS_THREAD_SIZE = 1024 * 1024
PREFERENCE = ("zstd", "br", "gzip")
LEVELS = {"zstd": 3, "br": 3}
"""Fixed low-CPU levels for a large body: a higher one costs several times the CPU for a few percent fewer bytes."""
SMALL_BODY_BYTES = 64 * 1024
SMALL_LEVELS = {"zstd": 9, "br": 5}
"""Levels for a body under ``SMALL_BODY_BYTES``: under 0.5 ms each there, and smaller than gzip 6, which level 3 is not."""
ENCODERS: dict[str, Callable[[bytes, int], bytes]] = {
    "gzip": lambda data, level: gzip.compress(data, compresslevel=min(level, 9)),
    "br": lambda data, level: brotli.compress(data, quality=min(level, 11)),
}
DECODERS: dict[str, Callable[[bytes], bytes]] = {"gzip": gzip.decompress, "br": brotli.decompress}
if zstd is not None:
    ENCODERS["zstd"] = lambda data, level: zstd.compress(data, level=min(level, 22))
    DECODERS["zstd"] = zstd.decompress


class InflateLimitError(ValueError):
    """The compressed payload expands beyond the allowed size."""


class UnsupportedEncodingError(ValueError):
    """A request Content-Encoding that this server cannot decode."""


def safe_inflate(data: bytes, max_size: int = MAX_INFLATE_BYTES) -> bytes:
    """zlib-decompress *data*, raising InflateLimitError if the result would exceed *max_size*."""
    decompressor = zlib.decompressobj()
    out = decompressor.decompress(data, max_size + 1)
    if len(out) > max_size or decompressor.unconsumed_tail:
        raise InflateLimitError("compressed payload expands beyond allowed size")
    out += decompressor.flush()
    if len(out) > max_size:
        raise InflateLimitError("compressed payload expands beyond allowed size")
    return out


def inflate_body(body: bytes, encoding: str, max_size: int) -> bytes:
    """Decode a request body by its Content-Encoding, raising InflateLimitError past ``max_size`` bytes.

    The server inflates request bodies here and not in aiohttp, so a small compressed body cannot fill memory
    before the size limit applies.
    """
    if encoding in ("", "identity"):
        return body
    if encoding in ("gzip", "x-gzip", "deflate"):
        inflater = zlib.decompressobj(zlib.MAX_WBITS | 32)
        out = inflater.decompress(body, max_size + 1)
        complete = not inflater.unconsumed_tail and inflater.eof and not inflater.unused_data
    elif encoding == "br":
        decoder = brotli.Decompressor()
        out = decoder.process(body, output_buffer_limit=max_size + 1)
        complete = decoder.is_finished()
    elif encoding == "zstd" and zstd is not None:
        unzstd = zstd.ZstdDecompressor()
        out = unzstd.decompress(body, max_length=max_size + 1)
        complete = unzstd.eof and not unzstd.unused_data
    else:
        raise UnsupportedEncodingError(f"unsupported Content-Encoding {encoding}")
    if len(out) > max_size:
        raise InflateLimitError(f"request body inflates to more than {max_size} bytes")
    if not complete:
        raise ValueError(f"{encoding} request body is truncated or has trailing data")
    return out


def pick_encoding(offered: Iterable[str]) -> str | None:
    """The best encoding of the Accept-Encoding items ``offered`` that this side can encode."""
    names = set()
    for item in offered:
        name, *params = item.strip().lower().split(";")
        q = next((p.strip()[2:] for p in params if p.strip().startswith("q=")), "")
        try:
            accepted = not q or float(q) > 0
        except ValueError:
            accepted = False
        if accepted:
            names.add("gzip" if name.strip() == "*" else name.strip())
    return next((name for name in PREFERENCE if name in names and name in ENCODERS), None)


def decode_body(body: bytes, encoding: str | None) -> bytes:
    """``body`` with its Content-Encoding undone; a body with no encoding comes back as it is."""
    return DECODERS[encoding](body) if encoding else body


@web.middleware
async def compression_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
    """Compress a JSON response with the best encoding that the client accepts: zstd, br, then gzip."""
    response = await handler(request)

    if not isinstance(response, web.Response):
        return response

    encoding = pick_encoding(request.headers.get("Accept-Encoding", "").split(","))
    if encoding is None:
        return response

    if response.content_type and "json" not in response.content_type:
        return response

    body = response.body
    if not isinstance(body, (bytes, bytearray)) or len(body) < 256:
        return response

    from unshackle.core.config import config

    level = config.serve.get("compression_level", 1)
    if not level:
        return response
    level = (SMALL_LEVELS if len(body) < SMALL_BODY_BYTES else LEVELS).get(encoding, level)

    encode = ENCODERS[encoding]
    if len(body) > COMPRESS_THREAD_SIZE:
        response.body = await asyncio.to_thread(encode, bytes(body), level)
    else:
        response.body = encode(bytes(body), level)
    response.headers["Content-Encoding"] = encoding
    response.headers.add("Vary", "Accept-Encoding")
    return response
