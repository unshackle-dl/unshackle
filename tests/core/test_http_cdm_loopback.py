"""Each HTTP CDM adapter licenses a title end to end against a loopback stub of its API.

The stub answers the request shapes the adapter sends, so the test covers the wire form of each
adapter through ``Widevine.get_content_keys`` and ``PlayReady.get_content_keys``. The transforms and
conditions of the custom API are tables of direct calls.
"""

from __future__ import annotations

import base64
import json
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from uuid import UUID

import pytest
from pyplayready.system.pssh import PSSH as PlayReadyPssh
from pywidevine.pssh import PSSH as WidevinePssh
from requests import RequestException

from unshackle.core.cdm.custom_remote_cdm import CustomRemoteCDM
from unshackle.core.cdm.decrypt_labs_remote_cdm import DecryptLabsRemoteCDM
from unshackle.core.drm import PlayReady, Widevine

pytestmark = pytest.mark.unit

KID = UUID("00112233445566778899aabbccddeeff")
KEY = "0123456789abcdef0123456789abcdef"
CHALLENGE = b"loopback challenge"
LICENCE = b"loopback licence"
PR_LICENCE = "<License>loopback</License>"

Answer = Callable[[dict[str, Any]], dict[str, Any]]


class Api:
    """A loopback HTTP API: one answer per path, every request recorded."""

    def __init__(self) -> None:
        self.answers: dict[str, Answer] = {}
        self.requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []
        api = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                api.requests.append((self.path, dict(self.headers), body))
                answer = json.dumps(api.answers[self.path](body)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, *_: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"


@pytest.fixture
def api() -> Iterator[Api]:
    stub = Api()
    thread = threading.Thread(target=stub.server.serve_forever, daemon=True)
    thread.start()
    yield stub
    stub.server.shutdown()
    stub.server.server_close()


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def widevine_drm() -> Widevine:
    return Widevine(pssh=WidevinePssh.new(system_id=WidevinePssh.SystemId.Widevine, key_ids=[KID]), kid=KID)


def playready_drm() -> PlayReady:
    kid_xml = f'<KID ALGID="AESCTR" VALUE="{b64(KID.bytes_le)}"></KID>'
    header = (
        '<WRMHEADER xmlns="http://schemas.microsoft.com/DRM/2007/03/PlayReadyHeader" version="4.3.0.0">'
        f"<DATA><PROTECTINFO><KIDS>{kid_xml}</KIDS></PROTECTINFO></DATA></WRMHEADER>"
    ).encode("utf-16-le")
    pro = PlayReadyPssh.PlayreadyHeader.build(
        {"length": 10 + len(header), "records": [{"type": 1, "length": len(header), "data": header}]}
    )
    return PlayReady.from_pssh_b64(b64(pro))


def licence_for(expected: Any) -> Callable[..., Any]:
    def licence(*, challenge: Any, **_: Any) -> Any:
        assert challenge == CHALLENGE
        return expected

    return licence


def decrypt_labs_answers(api: Api, keys: Any) -> None:
    api.answers["/get-request"] = lambda body: {
        "message": "success",
        "message_type": "license-request",
        "challenge": b64(CHALLENGE),
        "session_id": "remote-1",
    }
    api.answers["/decrypt-response"] = lambda body: {"message": "success", "keys": keys}


def test_decrypt_labs_widevine(api: Api) -> None:
    decrypt_labs_answers(api, f"--key {KID.hex}:{KEY}\n")
    drm = widevine_drm()
    cdm = DecryptLabsRemoteCDM(secret="s3cret", host=api.url, device_name="L3", service_name="EXAMPLE")

    drm.get_content_keys(cdm, certificate=lambda **_: None, licence=licence_for(LICENCE))

    assert drm.content_keys == {KID: KEY}
    (path, headers, challenge_req), (_, _, keys_req) = api.requests
    assert headers["decrypt-labs-api-key"] == "s3cret"
    assert challenge_req == {
        "scheme": "L3",
        "init_data": drm.pssh.dumps(),
        "get_cached_keys_if_exists": True,
        "service": "EXAMPLE",
    }
    assert keys_req["session_id"] == "remote-1"
    assert keys_req["license_request"] == b64(CHALLENGE)
    assert keys_req["license_response"] == b64(LICENCE)


def test_decrypt_labs_playready(api: Api) -> None:
    decrypt_labs_answers(api, [{"kid": KID.hex, "key": KEY, "type": "CONTENT"}])
    drm = playready_drm()
    cdm = DecryptLabsRemoteCDM(secret="s3cret", host=api.url, device_name="SL3")

    drm.get_content_keys(cdm, certificate=lambda **_: None, licence=licence_for(PR_LICENCE))

    assert drm.content_keys == {KID: KEY}
    (_, _, challenge_req), (_, _, keys_req) = api.requests
    assert challenge_req["init_data"] == drm.pssh_b64
    assert keys_req["init_data"] == drm.pssh_b64
    assert base64.b64decode(keys_req["license_response"]) == PR_LICENCE.encode()


def test_decrypt_labs_cached_keys_need_no_licence(api: Api) -> None:
    api.answers["/get-request"] = lambda body: {
        "message": "success",
        "message_type": "cached-keys",
        "cached_keys": [{"kid": KID.hex, "key": KEY}],
    }
    drm = widevine_drm()
    cdm = DecryptLabsRemoteCDM(secret="s", host=api.url, device_name="L3")

    drm.get_content_keys(cdm, certificate=lambda **_: None, licence=licence_for(None))

    assert drm.content_keys == {KID: KEY}
    assert [path for path, _, _ in api.requests] == ["/get-request"]


KID_B = UUID("ffeeddccbbaa99887766554433221100")
KEY_B = "fedcba9876543210fedcba9876543210"


@pytest.mark.parametrize("second_answer", ["challenge", "refused"])
def test_decrypt_labs_partial_cache_asks_for_a_licence(api: Api, second_answer: str) -> None:
    """Cached keys that miss a KID make an L1 device ask again without the cache, then merge both sets."""
    answers = iter(
        [
            {"message": "success", "message_type": "cached-keys", "cached_keys": [{"kid": KID.hex, "key": KEY}]},
            {"message": "success", "challenge": b64(CHALLENGE), "session_id": "remote-1"}
            if second_answer == "challenge"
            else {"message": "refused"},
        ]
    )
    api.answers["/get-request"] = lambda body: next(answers)
    api.answers["/decrypt-response"] = lambda body: {"message": "success", "keys": f"--key {KID_B.hex}:{KEY_B}"}
    cdm = DecryptLabsRemoteCDM(secret="s", host=api.url, device_name="L1")
    session_id = cdm.open()
    cdm.set_required_kids([KID, KID_B], session_id=session_id)

    challenge = cdm.get_license_challenge(session_id, widevine_drm().pssh)
    if challenge:
        cdm.parse_license(session_id, LICENCE)

    keys = {k.kid: k.key.hex() for k in cdm.get_keys(session_id, "CONTENT")}
    requests = [(path, body.get("get_cached_keys_if_exists")) for path, _, body in api.requests]
    assert requests[:2] == [("/get-request", True), ("/get-request", False)]
    if second_answer == "challenge":
        assert challenge == CHALLENGE
        assert keys == {KID: KEY, KID_B: KEY_B}
    else:
        assert challenge == b""
        assert keys == {KID: KEY}


CUSTOM_CONFIG: dict[str, Any] = {
    "auth": {"type": "header", "header_name": "x-api-key", "key": "s3cret"},
    "endpoints": {"get_request": "/challenge", "decrypt_response": {"path": "/keys"}},
    "request_mapping": {"get_request": {"param_names": {"init_data": "pssh"}}},
    "response_mapping": {
        "get_request": {
            "fields": {"challenge": "data.challenge", "session_id": "data.session", "status": "status"},
            "success_conditions": ["status == ok"],
        },
        "decrypt_response": {"fields": {"keys": "data.keys"}, "key_fields": {"kid": "key_id", "key": "value"}},
    },
}


def custom_answers(api: Api) -> None:
    api.answers["/challenge"] = lambda body: {
        "status": "ok",
        "data": {"challenge": b64(CHALLENGE), "session": "remote-1"},
    }
    api.answers["/keys"] = lambda body: {"data": {"keys": [{"key_id": KID.hex, "value": KEY}]}}


@pytest.mark.parametrize(
    ("device", "drm_of", "licence"),
    [
        ({"name": "L3", "type": "CHROME"}, widevine_drm, LICENCE),
        ({"name": "SL3000", "type": "PLAYREADY"}, playready_drm, PR_LICENCE),
    ],
)
def test_custom_api(api: Api, device: dict[str, Any], drm_of: Callable[[], Any], licence: Any) -> None:
    custom_answers(api)
    drm = drm_of()
    cdm = CustomRemoteCDM(host=api.url, device=device, **CUSTOM_CONFIG)

    drm.get_content_keys(cdm, certificate=lambda **_: None, licence=licence_for(licence))

    assert drm.content_keys == {KID: KEY}
    (path, headers, challenge_req), (keys_path, _, keys_req) = api.requests
    assert (path, keys_path) == ("/challenge", "/keys")
    assert headers["x-api-key"] == "s3cret"
    assert challenge_req["scheme"] == device["name"]
    assert "init_data" not in challenge_req and challenge_req["pssh"]
    assert keys_req["session_id"] == "remote-1"
    assert keys_req["license_request"] == b64(CHALLENGE)


@pytest.mark.parametrize(
    ("auth", "sent"),
    [
        ({"type": "header", "key": "s3cret"}, "s3cret"),
        ({"type": "bearer", "bearer_token": "t0ken", "key": "unused"}, "Bearer t0ken"),
        ({"type": "bearer", "key": "s3cret"}, "Bearer s3cret"),
        ({"type": "basic", "username": "user", "password": "pass"}, f"Basic {b64(b'user:pass')}"),
    ],
    ids=["header", "bearer-token", "bearer-key", "basic"],
)
def test_custom_api_auth_header(api: Api, auth: dict[str, str], sent: str) -> None:
    custom_answers(api)
    cdm = CustomRemoteCDM(api.url, **{**CUSTOM_CONFIG, "auth": auth})

    cdm.get_license_challenge(cdm.open(), widevine_drm().pssh)

    assert api.requests[0][1]["Authorization"] == sent


def test_custom_api_request_mapping_runs_in_its_documented_order(api: Api) -> None:
    """Each step works on the output of the step before it, so another order sends another body."""
    custom_answers(api)
    mapping = {
        "param_names": {"scheme": "device", "init_data": "pssh"},
        "static_params": {"device": "static", "tier": "static"},
        "conditional_params": [
            {"condition": "device_type == CHROME", "params": {"tier": "chrome"}},
            {"condition": "is_playready == True", "params": {"tier": "playready"}},
            {"condition": "init_data exists", "params": {"has_init_data": True}},
        ],
        "transforms": [{"param": "tier", "type": "hex_encode"}, {"param": "absent", "type": "hex_encode"}],
        "nested_params": {"payload": ["pssh", "tier", "absent"], "empty": ["absent"]},
        "exclude_params": ["tier", "license_type", "absent"],
    }
    cdm = CustomRemoteCDM(api.url, **{**CUSTOM_CONFIG, "request_mapping": {"get_request": mapping}})
    pssh = widevine_drm().pssh

    cdm.get_license_challenge(cdm.open(), pssh)

    assert api.requests[0][2] == {
        "device": "static",
        "has_init_data": True,
        "privacy_mode": True,
        "payload": {"pssh": pssh.dumps(), "tier": b"chrome".hex()},
    }


def test_custom_api_cached_keys_need_no_licence(api: Api) -> None:
    """The first response type that matches wins, and an entry with no key is dropped."""
    keys = [
        {"id": KID.hex, "value": KEY},
        {"id": KID_B.hex, "value": KEY_B, "use": "SIGNING"},
        {"id": KID_B.hex},
    ]
    api.answers["/challenge"] = lambda body: {"result": {"source": "cache", "keys": json.dumps(keys)}}
    mapping = {
        "fields": {"source": "result.source", "keys": "result.keys", "absent": "result.source.name"},
        "transforms": [{"field": "keys", "type": "json_parse"}, {"field": "absent", "type": "json_parse"}],
        "response_types": [
            {"condition": "source == device", "type": "challenge"},
            {"condition": "source == cache", "type": "cached_keys"},
            {"condition": "keys exists", "type": "challenge"},
        ],
        "key_fields": {"kid": "id", "key": "value", "type": "use"},
    }
    drm: Any = widevine_drm()
    cdm = CustomRemoteCDM(api.url, endpoints=CUSTOM_CONFIG["endpoints"], response_mapping={"get_request": mapping})

    drm.get_content_keys(cdm, certificate=lambda **_: None, licence=licence_for(None))

    assert drm.content_keys == {KID: KEY}
    assert [path for path, _, _ in api.requests] == ["/challenge"]


def test_custom_api_partial_cache_asks_for_a_licence(api: Api) -> None:
    """Cached keys that miss a KID use the challenge of the same answer, then merge with the licence keys."""
    api.answers["/challenge"] = lambda body: {
        "keys": [{"kid": KID.hex, "key": KEY}],
        "challenge": b64(CHALLENGE),
        "session": "remote-1",
    }
    api.answers["/keys"] = lambda body: {"keys": [{"kid": KID_B.hex, "key": KEY_B}]}
    mapping = {
        "fields": {"keys": "keys", "challenge": "challenge", "session_id": "session"},
        "response_types": [{"condition": "keys exists", "type": "cached_keys"}],
    }
    cdm = CustomRemoteCDM(
        api.url,
        endpoints=CUSTOM_CONFIG["endpoints"],
        response_mapping={"get_request": mapping, "decrypt_response": {"fields": {"keys": "keys"}}},
    )
    session_id = cdm.open()
    cdm.set_required_kids([KID, KID_B], session_id=session_id)

    assert cdm.get_license_challenge(session_id, widevine_drm().pssh) == CHALLENGE
    cdm.parse_license(session_id, LICENCE)

    assert {k.kid: k.key.hex() for k in cdm.get_keys(session_id, "CONTENT")} == {KID: KEY, KID_B: KEY_B}


def test_custom_api_answer_with_no_challenge_and_no_keys_raises(api: Api) -> None:
    api.answers["/challenge"] = lambda body: {}
    cdm = CustomRemoteCDM(api.url, endpoints=CUSTOM_CONFIG["endpoints"])
    with pytest.raises(RequestException, match="did not contain challenge or cached keys"):
        cdm.get_license_challenge(cdm.open(), widevine_drm().pssh)


@pytest.mark.parametrize("refused", [False, True])
def test_custom_api_licence_request(api: Api, refused: bool) -> None:
    """The licence request has its own mapping, and its answer can hold the keys as text or a refusal."""
    custom_answers(api)
    api.answers["/keys"] = lambda body: (
        {"status": "failed", "error": "refused"} if refused else {"status": "ok", "keys": f"--key {KID.hex}:{KEY}"}
    )
    config = {
        **CUSTOM_CONFIG,
        "endpoints": {"get_request": {"path": "/challenge"}, "decrypt_response": "/keys"},
        "request_mapping": {
            "decrypt_response": {
                "param_names": {"license_response": "licence"},
                "exclude_params": ["scheme", "init_data", "license_request"],
            }
        },
        "response_mapping": {
            **CUSTOM_CONFIG["response_mapping"],
            "decrypt_response": {
                "fields": {"status": "status", "keys": "keys"},
                "success_conditions": ["status == ok"],
            },
        },
    }
    cdm = CustomRemoteCDM(api.url, **config)
    session_id = cdm.open()
    cdm.get_license_challenge(session_id, widevine_drm().pssh)

    if refused:
        with pytest.raises(RequestException, match="^License decrypt error: refused$"):
            cdm.parse_license(session_id, LICENCE)
    else:
        cdm.parse_license(session_id, LICENCE)
        assert [(k.kid, k.key.hex()) for k in cdm.get_keys(session_id, "CONTENT")] == [(KID, KEY)]
    assert api.requests[1][2] == {"session_id": "remote-1", "licence": b64(LICENCE)}


@pytest.mark.parametrize(
    ("answer", "error_fields", "text"),
    [
        ({"error": "refused", "message": "quota used", "details": "refused"}, {}, "refused - quota used"),
        ({"error": "refused", "info": {"why": "quota used"}}, {"error_fields": ["info.why"]}, "quota used"),
        ({"message": ""}, {}, "Unknown error"),
    ],
    ids=["default-fields", "named-field", "no-text"],
)
def test_custom_api_failed_success_condition_raises_the_error_text(
    api: Api, answer: dict[str, Any], error_fields: dict[str, Any], text: str
) -> None:
    api.answers["/challenge"] = lambda body: {"status": "ok", **answer}
    mapping = {
        "fields": {"status": "status", "challenge": "challenge"},
        "success_conditions": ["status == ok", "challenge exists"],
        **error_fields,
    }
    cdm = CustomRemoteCDM(api.url, endpoints=CUSTOM_CONFIG["endpoints"], response_mapping={"get_request": mapping})

    with pytest.raises(RequestException, match=f"^API error: {text}$"):
        cdm.get_license_challenge(cdm.open(), widevine_drm().pssh)


@pytest.mark.parametrize(
    ("transform", "value", "expected"),
    [
        ("base64_encode", b"\xff\x00", "/wA="),
        ("base64_encode", "é", "w6k="),
        ("base64_decode", "/wA=", b"\xff\x00"),
        ("base64_decode", b"raw", b"raw"),
        ("hex_encode", b"\xff\x00", "ff00"),
        ("hex_encode", "é", "c3a9"),
        ("hex_encode", 7, 7),
        ("hex_decode", "ff00", b"\xff\x00"),
        ("hex_decode", b"raw", b"raw"),
        ("json_stringify", {"a": [1, None]}, '{"a": [1, null]}'),
        ("json_parse", '{"a": [1, null]}', {"a": [1, None]}),
        ("json_parse", {"a": 1}, {"a": 1}),
        (
            "parse_key_string",
            f"--key {KID.hex}:{KEY}\n\nno pair\n {KID_B.hex} : {KEY_B} \n",
            [
                {"kid": KID.hex, "key": KEY, "type": "CONTENT"},
                {"kid": KID_B.hex, "key": KEY_B, "type": "CONTENT"},
            ],
        ),
        ("parse_key_string", [{"kid": KID.hex}], [{"kid": KID.hex}]),
        ("no_such_transform", "same", "same"),
    ],
)
def test_custom_api_transforms(transform: str, value: Any, expected: Any) -> None:
    assert CustomRemoteCDM(host="https://cdm.example").apply_transform(value, transform) == expected


@pytest.mark.parametrize(
    ("condition", "met"),
    [
        ("message == 'success'", True),
        (' data.count == "0" ', True),
        ("message == refused", False),
        ("message != refused", True),
        ("message != success", False),
        ("data.count exists", True),
        ("data.absent exists", False),
        ("message.success exists", False),
        ("data.empty == null", True),
        ("message == null", False),
        ("message != null", True),
        ("data.empty != null", False),
        ("message", False),
    ],
)
def test_custom_api_conditions(condition: str, met: bool) -> None:
    context = {"message": "success", "data": {"count": 0, "empty": None}}
    assert CustomRemoteCDM(host="https://cdm.example").evaluate_condition(condition, context) is met
