"""Unit tests for unshackle.core.api.errors."""

from __future__ import annotations

import json
import socket
import threading
from collections.abc import Callable

import pytest
import rnet
from rnet.exceptions import BodyError

from unshackle.core.api.errors import APIError, build_error_response, categorize_exception, handle_api_exception
from unshackle.core.remote_protocol import APIErrorCode, coded
from unshackle.core.session import MaxRetriesError

pytestmark = pytest.mark.unit


def _body(resp) -> dict:
    return json.loads(resp.body.decode("utf-8"))


def test_api_error_default_http_status_per_code() -> None:
    # Every live APIErrorCode and the status a client observes for it. This is the
    # status half of the error contract PRD 05 must preserve through the collapse.
    cases = {
        APIErrorCode.INVALID_INPUT: 400,
        APIErrorCode.INVALID_SERVICE: 400,
        APIErrorCode.INVALID_PROXY: 400,
        APIErrorCode.INVALID_PARAMETERS: 400,
        APIErrorCode.AUTH_FAILED: 401,
        APIErrorCode.FORBIDDEN: 403,
        APIErrorCode.CLIENT_OUTDATED: 426,
        APIErrorCode.GEOFENCE: 403,
        APIErrorCode.SERVER_CDM_CAPPED: 403,
        APIErrorCode.NOT_FOUND: 404,
        APIErrorCode.NO_CONTENT: 404,
        APIErrorCode.JOB_NOT_FOUND: 404,
        APIErrorCode.SESSION_NOT_FOUND: 404,
        APIErrorCode.TRACK_NOT_FOUND: 404,
        APIErrorCode.CONFLICT: 409,
        APIErrorCode.RATE_LIMITED: 429,
        APIErrorCode.INTERNAL_ERROR: 422,
        APIErrorCode.DOWNLOAD_ERROR: 422,
        APIErrorCode.WORKER_ERROR: 422,
        APIErrorCode.SERVICE_ERROR: 422,
        APIErrorCode.DRM_ERROR: 422,
        APIErrorCode.NETWORK_ERROR: 424,
        APIErrorCode.SERVICE_UNAVAILABLE: 424,
        APIErrorCode.SERVER_DRAINING: 409,
    }
    # Lock that the cases above are the *complete* live set; a new/removed code trips this.
    assert {c.name for c in cases} == {c.name for c in APIErrorCode}
    for code, expected in cases.items():
        assert APIError(code, "x").http_status == expected, code
    # the edge proxy can replace a 5xx body, so no code may default to one
    assert all(status < 500 for status in cases.values())


def test_api_error_explicit_http_status_overrides_default() -> None:
    err = APIError(APIErrorCode.INVALID_INPUT, "x", http_status=418)
    assert err.http_status == 418


def test_build_error_response_from_api_error() -> None:
    err = APIError(
        APIErrorCode.SESSION_NOT_FOUND,
        "no such session",
        details={"session_id": "abc"},
        retryable=False,
    )
    resp = build_error_response(err)
    assert resp.status == 404
    body = _body(resp)
    assert body["status"] == "error"
    assert body["error_code"] == "SESSION_NOT_FOUND"
    assert body["message"] == f"no such session (ref {body['ref']})"
    assert body["details"] == {"session_id": "abc"}
    assert "retryable" not in body
    assert "debug_info" not in body
    assert "timestamp" in body


def test_build_error_response_retryable_flag() -> None:
    err = APIError(APIErrorCode.NETWORK_ERROR, "boom", retryable=True)
    body = _body(build_error_response(err))
    assert body["retryable"] is True


def test_build_error_response_from_generic_exception() -> None:
    resp = build_error_response(RuntimeError("oops"))
    assert resp.status == 422
    body = _body(resp)
    assert body["error_code"] == "INTERNAL_ERROR"
    assert body["message"] == f"oops (ref {body['ref']})"


def test_categorize_fallback_names_no_exception_class() -> None:
    err = categorize_exception(RuntimeError("oops"), context={"op": "x"})
    assert err.error_code == APIErrorCode.INTERNAL_ERROR
    assert err.details == {"op": "x"}


def test_build_error_response_debug_mode_includes_traceback() -> None:
    try:
        raise ValueError("kaboom")
    except ValueError as e:
        resp = build_error_response(e, debug_mode=True, extra_debug_info={"foo": "bar"})
    body = _body(resp)
    assert body["debug_info"]["exception_type"] == "ValueError"
    assert "traceback" in body["debug_info"]
    assert body["debug_info"]["foo"] == "bar"


@pytest.mark.parametrize(
    "exc, expected_code",
    [
        (Exception("Invalid credentials provided"), APIErrorCode.AUTH_FAILED),
        (Exception("Connection refused"), APIErrorCode.NETWORK_ERROR),
        (TimeoutError("read timeout"), APIErrorCode.NETWORK_ERROR),
        (Exception("Not available in your region"), APIErrorCode.GEOFENCE),
        (Exception("Service is geoblocked in GB"), APIErrorCode.GEOFENCE),
        (Exception("Content is geo-blocked."), APIErrorCode.GEOFENCE),
        (Exception("Manifest request failed: GeoLocationBlocked"), APIErrorCode.GEOFENCE),
        (
            Exception("Service is not available in your region (GB)"),
            APIErrorCode.GEOFENCE,
        ),
        (Exception("Title not found"), APIErrorCode.NOT_FOUND),
        (Exception("HTTP 429 too many requests"), APIErrorCode.RATE_LIMITED),
        (Exception("DRM license fetch failed"), APIErrorCode.DRM_ERROR),
        (Exception("503 service unavailable"), APIErrorCode.SERVICE_UNAVAILABLE),
        (ValueError("malformed body"), APIErrorCode.INVALID_INPUT),
        (RuntimeError("totally novel failure xyz"), APIErrorCode.INTERNAL_ERROR),
    ],
)
def test_categorize_exception(exc: Exception, expected_code: APIErrorCode) -> None:
    api_err = categorize_exception(exc, context={"service": "EXAMPLE"})
    assert api_err.error_code == expected_code
    assert api_err.details.get("service") == "EXAMPLE"


def rnet_error(response: bytes) -> Exception:
    """The exception rnet raises on reading the JSON body of a loopback server that sends ``response`` and closes."""
    server = socket.create_server(("127.0.0.1", 0))

    def answer() -> None:
        conn, _ = server.accept()
        conn.recv(65536)
        conn.sendall(response)
        conn.close()

    threading.Thread(target=answer, daemon=True).start()
    with server, pytest.raises(Exception) as caught:
        rnet.BlockingClient(timeout=10).get(f"http://127.0.0.1:{server.getsockname()[1]}/").json()
    return caught.value


SHORT_BODY = b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n{"
SHORT_CHUNK_SIZE_LINE = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n1"
BAD_DEFLATE = b"HTTP/1.1 200 OK\r\nContent-Encoding: deflate\r\nContent-Length: 4\r\n\r\nZZZZ"


@pytest.mark.parametrize("wrapped", [False, True], ids=["bare", "after-retries"])
@pytest.mark.parametrize(
    "make",
    [
        lambda: rnet_error(SHORT_BODY),
        lambda: rnet_error(SHORT_CHUNK_SIZE_LINE),
        lambda: BodyError("body read failed"),
    ],
    ids=["short-body", "short-chunk-size-line", "body-error"],
)
def test_a_body_that_ended_early_is_a_retryable_network_error(make: Callable[[], Exception], wrapped: bool) -> None:
    exc = make()
    if wrapped:
        exc = MaxRetriesError(f"GET cdn.example failed after 6 attempts: {type(exc).__name__}", cause=exc)
    resp = handle_api_exception(exc)
    body = _body(resp)
    assert (resp.status, body["error_code"], body.get("retryable")) == (424, "NETWORK_ERROR", True)


def test_a_bad_content_encoding_is_no_network_error() -> None:
    assert categorize_exception(rnet_error(BAD_DEFLATE)).error_code != APIErrorCode.NETWORK_ERROR


def test_a_bare_rnet_error_reads_as_its_short_cause() -> None:
    err = categorize_exception(rnet_error(SHORT_BODY))
    assert err.message == "Network error occurred: DecodingError (IncompleteBody)"


def test_categorize_preserves_context() -> None:
    api_err = categorize_exception(ValueError("bad"), context={"op": "search"})
    assert api_err.details["op"] == "search"


def test_handle_api_exception_with_api_error_preserves_code() -> None:
    err = APIError(APIErrorCode.TRACK_NOT_FOUND, "no track")
    resp = handle_api_exception(err)
    body = _body(resp)
    assert body["error_code"] == "TRACK_NOT_FOUND"
    assert resp.status == 404


def test_handle_api_exception_categorizes_generic() -> None:
    resp = handle_api_exception(ConnectionError("oops"))
    body = _body(resp)
    assert body["error_code"] == "NETWORK_ERROR"


# Locks the FULL observable response (http status, error_code, retryable) that
# a client sees for a generic (non-APIError) exception flowing through the
# handle_api_exception funnel that every route's `except Exception` path calls.
# This is the equivalence reference: after the categorize_exception collapse,
# any tuple that changes here is a client-visible behaviour change, not a refactor.
@pytest.mark.parametrize(
    "exc, status, code, retryable",
    [
        (Exception("Invalid credentials provided"), 401, "AUTH_FAILED", False),
        (Exception("Connection refused"), 424, "NETWORK_ERROR", True),
        (TimeoutError("read timeout"), 424, "NETWORK_ERROR", True),
        (Exception("Not available in your region"), 403, "GEOFENCE", False),
        (Exception("Title not found"), 404, "NOT_FOUND", False),
        (Exception("HTTP 429 too many requests"), 429, "RATE_LIMITED", True),
        (Exception("DRM license fetch failed"), 422, "DRM_ERROR", False),
        (Exception("503 service unavailable"), 424, "SERVICE_UNAVAILABLE", True),
        (ValueError("malformed body"), 400, "INVALID_INPUT", False),
        (RuntimeError("totally novel failure xyz"), 422, "INTERNAL_ERROR", False),
    ],
)
def test_error_contract_generic_exception(exc: Exception, status: int, code: str, retryable: bool) -> None:
    resp = handle_api_exception(exc)
    assert resp.status == status
    body = _body(resp)
    assert body["error_code"] == code
    # retryable is only serialized when True (build_error_response omits it otherwise).
    assert body.get("retryable", False) is retryable


def test_error_contract_apierror_passthrough_full_shape() -> None:
    # APIError carriers keep status + code + message + details + retryable verbatim.
    err = APIError(APIErrorCode.RATE_LIMITED, "slow down", details={"retry_after": 5}, retryable=True)
    resp = handle_api_exception(err)
    assert resp.status == 429
    body = _body(resp)
    assert body["error_code"] == "RATE_LIMITED"
    assert body["message"] == f"slow down (ref {body['ref']})"
    assert body["details"] == {"retry_after": 5}
    assert body["retryable"] is True


async def test_outer_middleware_never_answers_5xx(aiohttp_client) -> None:
    from aiohttp import web

    from unshackle.core.api.routes import no_5xx_middleware

    async def broken(request: web.Request) -> web.Response:
        raise KeyError(request.headers["X-Secret-Key"])

    async def subapp_500(_request: web.Request) -> web.Response:
        return web.json_response({"status": 500, "message": "device error"}, status=500)

    app = web.Application(middlewares=[no_5xx_middleware])
    app.router.add_get("/broken", broken)
    app.router.add_get("/subapp", subapp_500)
    client = await aiohttp_client(app)

    resp = await client.get("/broken", headers={"X-Secret-Key": "leaky-key"})
    assert resp.status == 422
    body = await resp.json()
    assert body["error_code"] == "INTERNAL_ERROR" and "leaky-key" not in json.dumps(body)

    resp = await client.get("/subapp")
    assert resp.status == 422 and (await resp.json())["message"] == "device error"
    assert (await client.get("/missing")).status == 404


def test_categorize_system_exit_is_a_service_error() -> None:
    err = categorize_exception(SystemExit(1), {"service": "EXAMPLE"})
    assert err.error_code == APIErrorCode.SERVICE_ERROR
    assert err.message == "Service EXAMPLE exited"


@pytest.mark.parametrize(
    "code, message",
    [
        (APIErrorCode.GEOFENCE, "login token expired"),
        (APIErrorCode.INVALID_PROXY, "region not available in GB"),
        (APIErrorCode.AUTH_FAILED, "read timeout"),
        (APIErrorCode.NETWORK_ERROR, "license refused"),
        (APIErrorCode.NOT_FOUND, "the proxy failed"),
        (APIErrorCode.RATE_LIMITED, "not found"),
        (APIErrorCode.DRM_ERROR, "proxy check failed"),
        (APIErrorCode.SERVICE_UNAVAILABLE, "invalid input"),
        (APIErrorCode.SERVICE_ERROR, "Docker not found"),
        (APIErrorCode.INTERNAL_ERROR, "connection refused"),
    ],
)
def test_a_coded_exception_keeps_its_code_whatever_its_message_says(code: APIErrorCode, message: str) -> None:
    err = categorize_exception(coded(RuntimeError(message), code), {"service": "EXAMPLE"})
    assert err.error_code == code
    assert err.retryable is (
        code in {APIErrorCode.NETWORK_ERROR, APIErrorCode.RATE_LIMITED, APIErrorCode.SERVICE_UNAVAILABLE}
    )
    assert err.message.endswith(message) and err.details["service"] == "EXAMPLE"


def test_a_coded_exception_gets_the_message_prefix_of_its_keyword_twin() -> None:
    coded_err = categorize_exception(coded(ValueError("Service is not available in GB"), APIErrorCode.GEOFENCE))
    guessed = categorize_exception(ValueError("Service is not available in GB"))
    assert (coded_err.message, coded_err.details) == (guessed.message, guessed.details)


def test_a_coded_cause_names_the_code_of_its_wrapper() -> None:
    try:
        try:
            raise coded(ValueError("bad"), APIErrorCode.INVALID_PROXY)
        except ValueError as e:
            raise RuntimeError("license step failed") from e
    except RuntimeError as wrapper:
        err = categorize_exception(wrapper)
    assert err.error_code == APIErrorCode.INVALID_PROXY
    assert err.message.endswith("bad")


def test_the_wrapper_code_wins_over_the_cause_code() -> None:
    try:
        try:
            raise coded(ValueError("bad"), APIErrorCode.INVALID_PROXY)
        except ValueError as e:
            raise coded(RuntimeError("outer"), APIErrorCode.DRM_ERROR) from e
    except RuntimeError as wrapper:
        assert categorize_exception(wrapper).error_code == APIErrorCode.DRM_ERROR


def test_an_error_code_that_is_no_api_code_falls_back_to_the_keywords() -> None:
    exc = RuntimeError("Connection refused")
    exc.error_code = 104  # type: ignore[attr-defined]
    assert categorize_exception(exc).error_code == APIErrorCode.NETWORK_ERROR


def test_a_system_exit_stays_a_service_error_whatever_its_cause_names() -> None:
    try:
        try:
            raise coded(ValueError("bad"), APIErrorCode.INVALID_PROXY)
        except ValueError as e:
            raise SystemExit(1) from e
    except SystemExit as exit_:
        assert categorize_exception(exit_).error_code == APIErrorCode.SERVICE_ERROR


@pytest.mark.parametrize(
    "error",
    [
        APIError(
            APIErrorCode.SERVICE_ERROR,
            "Licence request failed: 403 Client Error: Forbidden for url: https://lic.example.com/wv?token=s3cr3t&kid=1",
        ),
        RuntimeError("Failed to initialize service: 403 for url: https://lic.example.com/wv?token=s3cr3t&kid=1"),
    ],
    ids=["api-error", "exception"],
)
def test_the_reply_masks_a_secret_in_the_error_text(error: Exception) -> None:
    """A service exception names the URL it failed on, and a server-account login puts the operator's token there."""
    resp = build_error_response(error)
    body = _body(resp)
    assert "s3cr3t" not in body["message"]
    assert "s3cr3t" not in resp["error"]["message"]
    assert "https://lic.example.com/wv?token=***&kid=1" in body["message"]
