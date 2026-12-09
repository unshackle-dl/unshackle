"""Unit tests for unshackle.core.api.compression.compression_middleware."""

from __future__ import annotations

import asyncio
import gzip
import json
import tracemalloc

import pytest
from aiohttp import web

from unshackle.core.api.compression import (
    ENCODERS,
    InflateLimitError,
    compression_middleware,
    decode_body,
    inflate_body,
    pick_encoding,
)

pytestmark = pytest.mark.unit


class _FakeReq:
    def __init__(self, accept_encoding: str = "gzip") -> None:
        self.headers = {"Accept-Encoding": accept_encoding}


def run(coro):
    return asyncio.run(coro)


def test_skips_when_client_does_not_accept_gzip() -> None:
    body_json = json.dumps({"data": "x" * 4096}).encode()

    async def handler(req):  # noqa: ARG001
        return web.json_response({"data": "x" * 4096})

    req = _FakeReq(accept_encoding="identity")
    resp = run(compression_middleware(req, handler))
    assert resp.headers.get("Content-Encoding") != "gzip"
    assert resp.body == body_json or len(resp.body) >= len(body_json) - 8


def test_compresses_large_json_when_accepted() -> None:
    big = {"data": "x" * 4096}

    async def handler(req):  # noqa: ARG001
        return web.json_response(big)

    resp = run(compression_middleware(_FakeReq(), handler))
    assert resp.headers.get("Content-Encoding") == "gzip"
    assert resp.headers.get("Vary") == "Accept-Encoding"
    decompressed = gzip.decompress(resp.body)
    assert json.loads(decompressed) == big
    assert resp.content_length == len(resp.body)


@pytest.mark.parametrize(
    ("accept", "chosen"),
    [
        ("gzip, deflate, br, zstd", "zstd" if "zstd" in ENCODERS else "br"),
        ("gzip, br", "br"),
        ("gzip, br;q=0", "gzip"),
        ("gzip, br;q=0.0000", "gzip"),
        ("gzip;q=0.5, br;q=x", "gzip"),
        ("identity", None),
        ("*", "gzip"),
        ("gzip;q=1.0;foo=1", "gzip"),
    ],
)
def test_the_best_accepted_encoding_wins(accept, chosen) -> None:
    assert pick_encoding(accept.split(",")) == chosen


@pytest.mark.parametrize("encoding", sorted(ENCODERS))
def test_each_encoding_round_trips_a_response(encoding) -> None:
    big = {"data": "x" * 4096}

    async def handler(req):  # noqa: ARG001
        return web.json_response(big)

    resp = run(compression_middleware(_FakeReq(encoding), handler))
    assert resp.headers.get("Content-Encoding") == encoding
    assert json.loads(decode_body(resp.body, resp.headers["Content-Encoding"])) == big


@pytest.mark.parametrize("encoding", sorted(ENCODERS))
def test_a_request_body_inflates_up_to_its_cap_and_no_further(encoding) -> None:
    body = ENCODERS[encoding](b"x" * 1000, 3)

    assert inflate_body(body, encoding, 1000) == b"x" * 1000
    with pytest.raises(InflateLimitError):
        inflate_body(body, encoding, 999)
    with pytest.raises(ValueError):
        inflate_body(body[: len(body) // 2], encoding, 1000)


def test_a_request_body_with_no_encoding_is_unchanged_and_an_unknown_one_is_refused() -> None:
    assert inflate_body(b"{}", "", 1) == b"{}"
    with pytest.raises(ValueError, match="unsupported"):
        inflate_body(b"{}", "compress", 10)


@pytest.mark.parametrize("encoding", sorted(ENCODERS))
def test_a_request_body_past_its_cap_is_refused_without_inflating_it_whole(encoding) -> None:
    body = ENCODERS[encoding](b"x" * (64 * 1024 * 1024), 3)

    tracemalloc.start()
    try:
        with pytest.raises(InflateLimitError):
            inflate_body(body, encoding, 1000)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert peak < 8 * 1024 * 1024


@pytest.mark.parametrize("encoding", sorted(set(ENCODERS) & {"gzip", "zstd"}))
def test_a_request_body_with_trailing_data_is_refused(encoding) -> None:
    body = ENCODERS[encoding](b"{}", 3)

    with pytest.raises(ValueError, match="trailing"):
        inflate_body(body + body, encoding, 1000)


@pytest.mark.parametrize("encoding", sorted(set(ENCODERS) & {"br", "zstd"}))
def test_a_small_reply_gets_the_higher_level_and_a_large_one_level_3(encoding) -> None:
    from unshackle.core.api.compression import LEVELS, SMALL_BODY_BYTES, SMALL_LEVELS

    for size, levels in ((1000, SMALL_LEVELS), (SMALL_BODY_BYTES, LEVELS)):
        payload = {"data": "x" * size}

        async def handler(req, payload=payload):  # noqa: ARG001
            return web.json_response(payload)

        resp = run(compression_middleware(_FakeReq(encoding), handler))
        assert resp.body == ENCODERS[encoding](json.dumps(payload).encode(), levels[encoding])
