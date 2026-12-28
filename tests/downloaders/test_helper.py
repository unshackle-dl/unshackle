"""The boltcutter wrapper: what it copies from the HTTP session, how it finds the binary, and how it reads its events."""

from __future__ import annotations

import errno
import hashlib
import logging
import random
import re
import sys
import threading
from collections.abc import Callable, Iterator
from http.cookiejar import CookieJar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock

import click
import pytest
import requests.sessions
import rnet
from requests import HTTPError, Request, Session
from requests.auth import AuthBase
from requests.cookies import create_cookie
from requests.exceptions import InvalidHeader, SSLError
from requests.utils import select_proxy

from unshackle.core.api.errors import categorize_exception
from unshackle.core.constants import DOWNLOAD_CANCELLED, DownloadCancelled
from unshackle.core.downloaders import helper
from unshackle.core.remote_protocol import APIErrorCode
from unshackle.core.session import RnetSession

PAYLOAD = random.Random(7).randbytes(300 << 10)
# the Range of the first request of one URL, up to the RANGE_PARALLEL_MIN_SIZE of the native fixture
FIRST = f"bytes=0-{(64 << 10) - 1}"


def cookie_header(job: dict, index: int) -> str | None:
    return next((v for k, v in job["segments"][index]["headers"] if k == "Cookie"), None)


def test_build_job_sends_a_cookie_only_to_its_domain(tmp_path: Path) -> None:
    jar = CookieJar()
    jar.set_cookie(create_cookie("auth", "secret", domain="api.example.com"))
    items = [
        dict(url="https://api.example.com/seg/0", save_path=tmp_path / "0"),
        dict(url="https://cdn.other.example/seg/1", save_path=tmp_path / "1"),
    ]
    job = helper.build_job(items, dict(headers={}, cookies=jar), workers=2, segmented=True)
    assert cookie_header(job, 0) == "auth=secret"
    assert cookie_header(job, 1) is None


@pytest.mark.parametrize(
    ("path", "secure", "urls", "want", "reads"),
    [
        pytest.param(
            "/v/a/seg1",
            False,
            ["https://cdn.example/v/a/seg1", "https://cdn.example/v/a/seg10"],
            ["sid=1", None],
            2,
            id="path-below-the-folder",
        ),
        pytest.param(
            "/v/a",
            False,
            ["https://cdn.example/v/a/seg1", "https://cdn.example/v/b/../a/seg2", "https://cdn.example/v/a/../b/seg3"],
            ["sid=1", "sid=1", None],
            2,
            id="dot-segment",
        ),
        pytest.param(
            "/",
            True,
            ["https://cdn.example/v/seg1", "https://cdn.example/v/seg2", "http://cdn.example/v/seg3"],
            ["sid=1", "sid=1", None],
            2,
            id="secure",
        ),
    ],
)
def test_an_rnet_job_reads_the_jar_once_per_scheme_host_and_folder(
    path: str,
    secure: bool,
    urls: list[str],
    want: list[str | None],
    reads: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = RnetSession()
    session.cookies.set("sid", "1", domain="cdn.example", path=path, secure=secure)
    read = Mock(wraps=helper.get_cookie_header)
    monkeypatch.setattr(helper, "get_cookie_header", read)
    items = [dict(url=u, save_path=tmp_path / str(i)) for i, u in enumerate(urls)]
    job = helper.build_job(items, helper.session_spec(session), 4, True)
    assert [cookie_header(job, i) for i in range(len(urls))] == want
    assert read.call_count == reads


@pytest.mark.parametrize("session", [RnetSession, Session])
def test_a_cookie_with_no_path_for_another_host_does_not_stop_the_job(
    session: Callable[[], RnetSession | Session], tmp_path: Path
) -> None:
    http = session()
    http.cookies.set("sid", "1", domain="cdn.example")
    http.cookies.set("other", "1", domain="other.example", path=None)
    url = "https://cdn.example/v/seg1"
    spec = helper.session_spec(http, urls=[url])
    job = helper.build_job([dict(url=url, save_path=tmp_path / "1")], spec, 4, True)
    assert cookie_header(job, 0) == "sid=1"


def test_each_segment_has_the_cookie_header_that_requests_gives_it(tmp_path: Path) -> None:
    session = Session()
    jar = session.cookies
    jar.set("root", "1", domain="cdn.example", path="/")
    jar.set("folder", "2", domain="cdn.example", path="/v/a")
    jar.set("file", "3", domain="cdn.example", path="/v/a/seg1")
    jar.set("secure", "4", domain="cdn.example", path="/", secure=True)
    jar.set("other", "5", domain="other.example", path="/")
    jar.set("parent", "6", domain=".example", path="/")
    jar.set("old", "7", domain="cdn.example", path="/", expires=1)
    jar.set("port", "8", domain="cdn.example", path="/", port="8443")
    urls = [
        "https://cdn.example/v/a/seg1",
        "https://cdn.example/v/a/seg10",
        "https://cdn.example/v/a/seg1/x",
        "http://cdn.example/v/a/seg2",
        "https://cdn.example:8443/v/b/seg",
        "https://other.example/v/a/seg1",
        "https://cdn.example/v/a%20b/seg",
        "https://cdn.example/",
        "https://cdn.example/v/a?q=1",
    ]
    items = [dict(url=u, save_path=tmp_path / str(i)) for i, u in enumerate(urls)]
    items.append(dict(url=urls[0], save_path=tmp_path / "own", headers={"Cookie": "own=1"}))
    items.append(dict(url=urls[0], save_path=tmp_path / "host", headers={"Host": "other.example"}))

    session.auth = ("user", "pass")
    got = [s["headers"] for s in helper.prepared(session, items)]

    want = [as_requests_sends(session, i)[1] for i in items]
    assert got == want
    cookies = [dict(h).get("Cookie") or "" for h in want]
    assert "file=3" in cookies[0] and "file=3" not in cookies[1]
    assert any(c.name == "old" for c in session.cookies)


def test_build_job_drops_a_session_accept_encoding(tmp_path: Path) -> None:
    items = [dict(url="https://cdn.example/seg/0", save_path=tmp_path / "0")]
    job = helper.build_job(items, dict(headers={"Accept-Encoding": "gzip", "X-Id": "1"}), 1, False)
    assert job["headers"] == [["X-Id", "1"]]


def as_requests_sends(session: Session, item: dict) -> list:
    """The URL, headers and proxy that requests prepares for one item on its own."""
    own = dict(item.get("headers") or {})
    if not any(k.lower() == "accept-encoding" for k in own):
        own["Accept-Encoding"] = "identity"
    request = session.prepare_request(Request("GET", item["url"], headers=own))
    url = str(request.url)
    proxies = session.merge_environment_settings(url, dict(item.get("proxies") or {}), True, None, None)["proxies"]
    return [url, helper.header_list(dict(request.headers)), select_proxy(url, proxies)]


@pytest.fixture
def netrc_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A netrc file for a.example, an HTTP and HTTPS proxy in the environment, and NO_PROXY for b.example."""
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(var, raising=False)
        monkeypatch.delenv(var.lower(), raising=False)
    netrc = tmp_path / "netrc"
    netrc.write_text("machine a.example login alice password one\n")
    monkeypatch.setenv("NETRC", str(netrc))
    monkeypatch.setenv("HTTPS_PROXY", "http://env-proxy.example:3128")
    monkeypatch.setenv("HTTP_PROXY", "http://env-proxy.example:3128")
    monkeypatch.setenv("NO_PROXY", "b.example")
    return netrc


def authorization(segment: dict) -> str | None:
    return next((v for k, v in segment["headers"] if k == "Authorization"), None)


@pytest.mark.parametrize("session_auth", [None, ("bob", "two")], ids=["netrc", "session-auth"])
def test_each_segment_is_the_request_requests_prepares_for_it(
    session_auth: tuple[str, str] | None, netrc_env: Path, tmp_path: Path
) -> None:
    session = Session()
    session.auth = session_auth
    session.cookies.set("sid", "42", domain="a.example")
    session.headers["X-Id"] = "7"
    items: list[dict] = [
        dict(url="https://a.example/seg/0?x=1"),
        dict(url="https://a.example/seg/1", headers={"Accept-Encoding": "gzip"}),
        dict(url="https://b.example/seg/2"),
        dict(url="https://carol:three@c.example/seg/3"),
        dict(url="https://a.example/seg/4", proxies={"https": "http://own-proxy.example:8080"}),
        dict(url="http://a.example/seg/5"),
        dict(url="https://b.example/seg/6", proxies={"no_proxy": "other.example"}),
    ]
    for index, item in enumerate(items):
        item["save_path"] = tmp_path / str(index)

    job = helper.build_job(items, helper.session_spec(session), 4, True)

    segments = job["segments"]
    assert [[s["url"], s["headers"], s["proxy"]] for s in segments] == [as_requests_sends(session, i) for i in items]
    assert ["Cookie", "sid=42"] in segments[0]["headers"]
    netrc_auth = "Basic YWxpY2U6b25l" if session_auth is None else "Basic Ym9iOnR3bw=="
    assert authorization(segments[0]) == netrc_auth
    assert authorization(segments[3]) == ("Basic Y2Fyb2w6dGhyZWU=" if session_auth is None else netrc_auth)
    assert [s["proxy"] for s in segments] == [
        "http://env-proxy.example:3128",
        "http://env-proxy.example:3128",
        None,
        "http://env-proxy.example:3128",
        "http://own-proxy.example:8080",
        "http://env-proxy.example:3128",
        "http://env-proxy.example:3128",
    ]


class PreparesItself(Session):
    """A requests session with its own prepare_request."""

    def prepare_request(self, request: Request) -> requests.PreparedRequest:
        return super().prepare_request(request)


class PassesOn(AuthBase):
    """A custom auth that hands each request back as it got it."""

    def __call__(self, r: requests.PreparedRequest) -> requests.PreparedRequest:
        return r


@pytest.mark.parametrize(
    ("kind", "settings", "calls"),
    [
        pytest.param(Session, {}, 2, id="once-per-folder"),
        pytest.param(Session, dict(auth=("bob", "two")), 2, id="basic-auth"),
        pytest.param(Session, dict(params={"at": "a b"}), 2, id="session-params"),
        pytest.param(Session, dict(auth=PassesOn()), 6, id="custom-auth"),
        pytest.param(PreparesItself, {}, 6, id="own-prepare_request"),
        pytest.param(RnetSession, {}, 2, id="rnet"),
    ],
)
def test_one_request_is_prepared_per_folder_unless_the_session_has_its_own_step(
    kind: type[Session | RnetSession], settings: dict, calls: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = kind()
    for name, value in settings.items():
        setattr(session, name, value)
    session.cookies.set("sid", "1", domain="cdn.example")
    items = [
        dict(url=f"https://cdn.example/{'ab'[i % 2]}/s{i}?n={i}%2B", headers={"Range": f"bytes={i}-{i + 9}"})
        for i in range(6)
    ]
    spec = helper.session_spec(session, urls=items)
    batch = [dict(item, save_path=tmp_path / str(i)) for i, item in enumerate(items)]
    prepare = Mock(wraps=requests.PreparedRequest.prepare)
    monkeypatch.setattr(requests.PreparedRequest, "prepare", lambda *args, **kwargs: prepare(*args, **kwargs))

    segments = helper.build_job(batch, spec, 4, True)["segments"]

    assert prepare.call_count == calls
    if isinstance(session, Session):
        assert [[s["url"], s["headers"], s["proxy"]] for s in segments] == [
            as_requests_sends(session, i) for i in items
        ]
    assert [dict(s["headers"])["Range"] for s in segments] == [i["headers"]["Range"] for i in items]


def test_a_range_that_requests_refuses_fails_the_job_after_a_plain_one(tmp_path: Path) -> None:
    items = [
        dict(url=f"https://cdn.example/v/{i}", headers={"Range": value}, save_path=tmp_path / str(i))
        for i, value in enumerate(("bytes=0-1", "bytes=2-3\r\nX-Id: 1"))
    ]
    with pytest.raises(InvalidHeader):
        helper.build_job(items, helper.session_spec(Session()), 4, True)


ODD_URLS = [
    "a b", "%7Ea", "%2Ba", "%2E%2E", "%2fa", "%zz", "\u00e9", "..", ".", "...", "../x", "x#f", "x?", "x?q=a b", "x?q=[1]",
    "x?q=%2F", "x?q=%2f", "x?q=%7E", "x?a=/../b", "x;p=1", "x\\y", "", "?q", "x?q=1#f",
]  # fmt: skip
ODD_BASES = [
    "https://cdn.example",
    "https://CDN.example/v/a/",
    "HTTPS://cdn.example/v/a/",
    "https://u:p@cdn.example/v/a/",
    "https://b\u00fccher.example/v/",
    "https://cdn.example:443/v/a/",
    "https://cdn.example/v/%7Ea/",
    "https://cdn.example/v/b/../a/",
    "https://cdn.example/v/a b/",
    " https://cdn.example/v/a/",
    "http://cdn.example/v/a/",
    "https://cdn.example/v/a?x=/",
]
ODD_HEADERS: list[dict] = [
    {"Range": "bytes=1-2"},
    {"Range": "bytes=3-"},
    {"Range": ""},
    {"Range": None},
    {"range": "bytes=4-5"},
    {"X-Id": "1", "Range": "bytes=1-2"},
    {"Range": "bytes=1-2", "X-Id": "1"},
    {"X-Id": "2"},
    {"Host": "other.example"},
    {"Cookie": "own=1"},
    {"X-Id": None},
]


@pytest.mark.parametrize(
    ("kind", "params"), [(Session, {}), (Session, {"at": "a b"}), (RnetSession, {})], ids=["requests", "params", "rnet"]
)
def test_an_item_gives_the_same_segment_in_a_batch_as_on_its_own(
    kind: Callable[[], Session | RnetSession], params: dict[str, str], netrc_env: Path, tmp_path: Path
) -> None:
    session = kind()
    session.params = params  # type: ignore[union-attr]
    session.cookies.set("sid", "1", domain="cdn.example")
    session.cookies.set("deep", "2", domain="cdn.example", path="/v/a/s1")
    session.cookies.set("other", "3", domain="other.example")
    folder = "https://cdn.example/v/b/"
    items: list[dict] = [dict(url=f"{folder}s{i}?n={i}") for i in range(3)]
    items += [dict(url=folder + name) for name in ODD_URLS]
    items += [dict(url=base + name) for base in ODD_BASES for name in ("s0", "s1", "s2")]
    items += [dict(url=f"{folder}s{i}", headers=own) for own in ODD_HEADERS for i in range(2)]
    items += [dict(url=f"{folder}s{i}", proxies={"https": f"http://p{i % 2}.example:8080"}) for i in range(4)]
    for index, item in enumerate(items):
        item["save_path"] = tmp_path / str(index)
    spec = helper.session_spec(session)

    alone = [dict(helper.build_job([item], spec, 4, True)["segments"][0], index=i) for i, item in enumerate(items)]

    assert helper.build_job(items, spec, 4, True)["segments"] == alone


def test_netrc_and_the_environment_are_read_once_per_host_and_again_for_each_job(
    netrc_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = Session()
    spec = helper.session_spec(session)
    merged = Mock(wraps=session.merge_environment_settings)
    monkeypatch.setattr(session, "merge_environment_settings", merged)
    looked_up = Mock(wraps=helper.get_netrc_auth)
    monkeypatch.setattr(helper, "get_netrc_auth", looked_up)
    monkeypatch.setattr(requests.sessions, "get_netrc_auth", lambda url: pytest.fail(f"requests read netrc for {url}"))
    hosts = ["a.example", "b.example"] * 3
    items = [dict(url=f"https://{host}/seg/{i}", save_path=tmp_path / str(i)) for i, host in enumerate(hosts)]

    helper.build_job(items, spec, 2, True)
    assert merged.call_count == looked_up.call_count == 2

    netrc_env.write_text("machine a.example login alice password two\n")
    monkeypatch.setenv("HTTPS_PROXY", "http://other-proxy.example:3128")
    job = helper.build_job(items, spec, 2, True)

    assert merged.call_count == looked_up.call_count == 4
    assert authorization(job["segments"][0]) == "Basic YWxpY2U6dHdv"
    assert job["segments"][0]["proxy"] == "http://other-proxy.example:3128"


def test_a_job_carries_the_netrc_login_of_each_host_when_requests_would_read_netrc(
    netrc_env: Path, tmp_path: Path
) -> None:
    netrc_env.write_text(
        "machine a.example login alice password one\nmachine z.example login u password \u20ac\ndefault login d password p\n",
        encoding="utf-8",
    )
    items = [dict(url="https://a.example/0", save_path=tmp_path / "0")]
    session = Session()
    session.auth = ("bob", "two")

    def logins() -> dict[str, str]:
        return helper.build_job(items, helper.session_spec(session), 1, True)["netrc"]

    assert logins() == {"a.example": "Basic YWxpY2U6b25l", "z.example": "", "default": "Basic ZDpw"}
    netrc_env.write_text("machine\n")
    assert logins() == {}
    netrc_env.unlink()
    assert logins() == {}
    netrc_env.write_text("machine a.example login alice password one\n")
    session.trust_env = False
    assert logins() == {}
    assert helper.build_job(items, helper.session_spec(RnetSession()), 1, True)["netrc"] == {}


def chrome(**options: bool) -> Callable[[], RnetSession]:
    return lambda: RnetSession(impersonate=rnet.Impersonate.Chrome131, **options)


@pytest.mark.parametrize(
    ("session", "versions"),
    [
        pytest.param(chrome(http1_only=True), (True, False), id="rnet-http1_only"),
        pytest.param(chrome(http2_only=True), (False, True), id="rnet-http2_only"),
        pytest.param(chrome(), (False, False), id="rnet"),
        pytest.param(Session, (True, False), id="requests"),
    ],
)
def test_the_job_keeps_the_http_version_of_the_session(
    session: Callable[[], object], versions: tuple[bool, bool], tmp_path: Path
) -> None:
    spec = helper.session_spec(session())
    job = helper.build_job([dict(url="https://cdn.example/0", save_path=tmp_path / "0")], spec, 1, False)
    assert (job["http1_only"], job["http2_only"]) == versions


@pytest.mark.parametrize(
    ("spoken", "says"),
    [
        pytest.param(helper.PROTOCOL, None, id="job-protocol"),
        pytest.param(helper.PROTOCOL - 1, f"speaks job protocol {helper.PROTOCOL - 1}", id="other-protocol"),
        pytest.param(None, "gives no job protocol", id="no-protocol"),
    ],
)
def test_binary_gives_the_binary_of_the_job_protocol_and_fails_in_one_line_for_another(
    spoken: int | None, says: str | None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    binary = tmp_path / "boltcutter"
    binary.write_bytes(b"")
    monkeypatch.setattr(helper, "locate", lambda: binary)
    monkeypatch.setattr(helper, "protocol", lambda path: spoken)
    if says is None:
        assert helper.binary() == binary
        return
    with pytest.raises(click.ClickException) as caught:
        helper.binary()
    assert caught.value.message == f"boltcutter {binary} {says}, unshackle needs {helper.PROTOCOL}"
    assert categorize_exception(caught.value).error_code == APIErrorCode.DOWNLOAD_ERROR


def test_binary_fails_in_one_line_when_no_binary_is_found(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(helper, "locate", lambda: None)
    monkeypatch.setattr(helper.sysconfig, "get_path", lambda key: str(tmp_path / "scripts"))
    with pytest.raises(click.ClickException) as caught:
        helper.binary()
    assert caught.value.message == f"No boltcutter binary in {tmp_path / 'scripts'}, the binaries folders or PATH"
    assert "\n" not in caught.value.message
    assert categorize_exception(caught.value).error_code == APIErrorCode.DOWNLOAD_ERROR


def test_a_disk_error_event_is_a_coded_oserror_with_its_errno_and_no_url() -> None:
    exc = helper.failure(
        {"kind": "disk", "errno": errno.ENOSPC, "message": "No space left on device"}, "http://x/0.mp4"
    )
    assert isinstance(exc, OSError) and exc.errno == errno.ENOSPC
    assert "http://x" not in str(exc)
    assert categorize_exception(exc).error_code == APIErrorCode.DOWNLOAD_ERROR


def test_env_check_lists_no_boltcutter_of_another_job_protocol(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from unshackle.commands.env import get_dependencies

    monkeypatch.setattr(helper, "locate", lambda: tmp_path / "boltcutter")
    monkeypatch.setattr(helper, "protocol", lambda path: helper.PROTOCOL - 1)
    assert next(d for d in get_dependencies() if d["name"] == "boltcutter")["binary"] is None


@pytest.mark.parametrize(
    ("protocols", "expected"),
    [
        pytest.param({"scripts": helper.PROTOCOL, "path": helper.PROTOCOL}, "scripts", id="scripts-first"),
        pytest.param({"path": helper.PROTOCOL}, "path", id="path-fallback"),
        pytest.param({"scripts": helper.PROTOCOL - 1, "path": helper.PROTOCOL}, "path", id="protocol-wins"),
        pytest.param(
            {"scripts": helper.PROTOCOL - 1, "path": helper.PROTOCOL - 1}, "scripts", id="stale-scripts-first"
        ),
        pytest.param({"scripts": helper.PROTOCOL - 1}, "scripts", id="stale-only"),
        pytest.param({}, None, id="none"),
    ],
)
def test_locate_prefers_the_scripts_folder_and_the_job_protocol(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, protocols: dict[str, int], expected: str | None
) -> None:
    name = "boltcutter.exe" if sys.platform == "win32" else "boltcutter"
    paths = {where: tmp_path / where / name for where in ("scripts", "path")}
    if "scripts" in protocols:
        paths["scripts"].parent.mkdir()
        paths["scripts"].write_bytes(b"")
        paths["scripts"].chmod(0o755)
    monkeypatch.setattr(helper.sysconfig, "get_path", lambda key: str(tmp_path / "scripts"))
    monkeypatch.setattr(helper.binaries, "find", lambda *names: paths["path"] if "path" in protocols else None)
    monkeypatch.setattr(helper, "protocol", lambda path: protocols[path.parent.name])
    assert helper.locate() == (paths[expected] if expected else None)


def test_a_status_error_becomes_the_http_error_download_raises() -> None:
    exc = helper.failure(
        dict(kind="status", status=403, message="403 Forbidden", note="gave up after 5 failed attempts")
    )
    assert isinstance(exc, HTTPError)
    assert exc.response is not None and exc.response.status_code == 403
    assert exc.__notes__ == ["gave up after 5 failed attempts"]


def test_a_tls_error_is_a_network_error_whatever_its_host_is_called() -> None:
    exc = helper.failure(dict(kind="tls", message="TLS handshake with auth.region.example failed: [CERTIFICATE]"))
    assert isinstance(exc, SSLError)
    assert categorize_exception(exc).error_code == APIErrorCode.NETWORK_ERROR


def test_every_rnet_preset_gets_a_wreq_util_profile_name() -> None:
    assert helper.emulation_name("Safari17_4_1") == "safari_17.4.1"
    assert helper.emulation_name("OkHttp4_12") == "okhttp_4.12"
    assert helper.emulation_name("SafariIPad18") == "safari_ipad_18"
    shape = re.compile(r"[a-z]+(_[a-z]+)*_\d+(\.\d+)*")
    presets = [name for name in dir(rnet.Impersonate) if not name.startswith("_")]
    assert [name for name in presets if not shape.fullmatch(helper.emulation_name(name) or "")] == []


class RangeServer(ThreadingHTTPServer):
    """A loopback server of PAYLOAD that records each Range it gets."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), RangeHandler)
        self.lock = threading.Lock()
        self.ranges: list[str | None] = []
        self.plain = False
        self.part_status: int | None = None
        self.hold_parts: threading.Event | None = None

    def handle_error(self, request: object, client_address: object) -> None:
        pass


class RangeHandler(BaseHTTPRequestHandler):
    server: RangeServer

    def do_GET(self) -> None:
        srv = self.server
        rng = self.headers.get("Range")
        with srv.lock:
            is_part = bool(rng and srv.ranges)
            srv.ranges.append(rng)
        part_status = srv.part_status
        if is_part and srv.hold_parts is not None:
            DOWNLOAD_CANCELLED.set()
            srv.hold_parts.wait(10)
        if is_part and part_status:
            self.send_response(part_status)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if not rng or srv.plain:
            self.send_response(200)
            self.send_header("Content-Length", str(len(PAYLOAD)))
            self.end_headers()
            self.wfile.write(PAYLOAD)
            return
        first, _, last = rng.removeprefix("bytes=").partition("-")
        start, end = int(first), min(int(last or len(PAYLOAD) - 1), len(PAYLOAD) - 1)
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {start}-{end}/{len(PAYLOAD)}")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        self.wfile.write(PAYLOAD[start : end + 1])

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def server() -> Iterator[RangeServer]:
    srv = RangeServer()
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()


def fetch(srv: RangeServer, paths: list[Path], workers: int = 4) -> list[dict]:
    spec = helper.session_spec(Session())
    url = f"http://127.0.0.1:{srv.server_address[1]}/file"
    items = [dict(url=url, save_path=path) for path in paths]
    return list(helper.requests(items, spec, workers, segmented=len(paths) > 1))


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.mark.usefixtures("native")
def test_one_url_downloads_in_ranged_parts(server: RangeServer, tmp_path: Path) -> None:
    save = tmp_path / "out.bin"
    events = fetch(server, [save])
    parts = {r for r in server.ranges[1:] if r}
    assert server.ranges[0] == FIRST and len(parts) >= 2
    assert digest(save.read_bytes()) == digest(PAYLOAD)
    assert not (tmp_path / "out.bin.!dev").exists()
    assert dict(total=len(PAYLOAD)) in events
    assert dict(file_downloaded=save, written=len(PAYLOAD)) in events


@pytest.mark.usefixtures("native")
def test_a_server_without_ranges_gets_one_sequential_download(server: RangeServer, tmp_path: Path) -> None:
    server.plain = True
    save = tmp_path / "out.bin"
    fetch(server, [save])
    assert server.ranges == [FIRST]
    assert digest(save.read_bytes()) == digest(PAYLOAD)


@pytest.mark.usefixtures("native")
def test_a_failed_part_falls_back_to_one_sequential_download(server: RangeServer, tmp_path: Path) -> None:
    server.part_status = 500
    save = tmp_path / "out.bin"
    fetch(server, [save])
    assert server.ranges[0] == FIRST and server.ranges[1] not in (FIRST, None)
    assert server.ranges.count(None) == 1
    assert digest(save.read_bytes()) == digest(PAYLOAD)
    assert not (tmp_path / "out.bin.!dev").exists()


@pytest.mark.usefixtures("native")
def test_a_part_refused_for_good_fails_without_a_fallback(server: RangeServer, tmp_path: Path) -> None:
    server.part_status = 403
    save = tmp_path / "out.bin"
    with pytest.raises(HTTPError) as caught:
        fetch(server, [save])
    assert caught.value.response is not None and caught.value.response.status_code == 403
    assert None not in server.ranges
    assert not save.exists() and not (tmp_path / "out.bin.!dev").exists()


@pytest.mark.usefixtures("native")
def test_a_file_error_names_the_file(server: RangeServer, tmp_path: Path) -> None:
    paths = [tmp_path / "gone" / f"{i}.bin" for i in range(2)]
    with pytest.raises(OSError, match=re.escape(str(paths[0].parent))):
        fetch(server, paths)


class Ledger:
    """A speed limiter that records each consume and never waits."""

    def __init__(self, rate: float) -> None:
        self.rate = rate
        self.taken: list[int] = []

    def consume(self, n: int) -> None:
        self.taken.append(n)


@pytest.mark.usefixtures("native")
@pytest.mark.parametrize("count", [1, 3])
def test_a_speed_limit_grants_every_byte_the_helper_writes(
    count: int, server: RangeServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = Ledger(1e5)
    monkeypatch.setattr(helper.dl, "speed_limiter", ledger)
    paths = [tmp_path / f"{i}.bin" for i in range(count)]
    fetch(server, paths)
    assert all(digest(path.read_bytes()) == digest(PAYLOAD) for path in paths)
    written = count * len(PAYLOAD)
    assert written <= sum(ledger.taken) < written + 2 * max(ledger.taken)
    assert server.ranges == [None] * count


@pytest.mark.usefixtures("native")
def test_a_wait_for_a_grant_is_not_a_read_timeout(
    server: RangeServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class SlowSecond(Ledger):
        def consume(self, n: int) -> None:
            super().consume(n)
            if len(self.taken) == 2:
                threading.Event().wait(1.0)

    monkeypatch.setattr(helper.dl, "rnet_read_timeout", lambda: 0.3)
    monkeypatch.setattr(helper.dl, "speed_limiter", SlowSecond(1e5))
    save = tmp_path / "out.bin"
    fetch(server, [save])
    assert digest(save.read_bytes()) == digest(PAYLOAD)


@pytest.mark.usefixtures("native")
def test_a_cancel_leaves_ranged_parts_unfinished(server: RangeServer, tmp_path: Path) -> None:
    server.hold_parts = threading.Event()
    save = tmp_path / "out.bin"
    try:
        with pytest.raises(DownloadCancelled):
            fetch(server, [save])
    finally:
        server.hold_parts.set()
    assert save.exists() and (tmp_path / "out.bin.!dev").exists()


class Cut:
    """A process that wrote lines up to a cut one, then died."""

    def __init__(self, lines: list[bytes]) -> None:
        self.proc = Mock(stdout=iter(lines), stdin=Mock())
        self.closed = 0

    def tell(self, line: dict) -> None:
        pass

    def close(self) -> str:
        self.closed += 1
        return "exited with 134: memory allocation failed"


def stand_in(monkeypatch: pytest.MonkeyPatch, lines: list[bytes]) -> Cut:
    """Put a process that writes the event lines in place of boltcutter."""
    worker = Cut(lines)
    monkeypatch.setattr(helper, "binary", lambda: "boltcutter")
    monkeypatch.setattr(helper, "take", lambda session, path: worker)
    monkeypatch.setattr(helper, "start", lambda worker, path, line: worker)
    return worker


def unknown_kind_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "boltcutter" and "unknown kind" in r.getMessage()]


BATCH = dict(segmented=True, grant=0, adaptive=False, default_workers=False, hooks=False, workers=1, segments=[])


def test_a_cut_event_line_gives_the_exit_of_the_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    worker = stand_in(monkeypatch, [b'{"ev": "total", "n": 5}\n', b'{"ev": "file", "ind'])
    events = []
    with pytest.raises(OSError, match=r"stopped before the batch ended \(exited with 134: memory allocation failed\)"):
        events.extend(helper.run(dict(BATCH)))
    assert events == [dict(total=5)] and worker.closed == 1


def test_a_cut_line_after_a_cancel_ends_the_merged_events(monkeypatch: pytest.MonkeyPatch) -> None:
    kids, merged = b'{"ev": "kids", "index": 2, "kids": [["aa"]]}\n', b'{"ev": "merged", "cursor": 3, "length": 900}\n'
    worker = stand_in(monkeypatch, [kids, merged, b'{"ev": "merged", "cur'])
    DOWNLOAD_CANCELLED.set()
    try:
        events = list(helper.run(dict(BATCH, merge={})))
    finally:
        DOWNLOAD_CANCELLED.clear()
    assert events == [dict(kids=(2, [["aa"]])), dict(merged=(3, 900))] and worker.closed == 1


def test_each_unknown_event_kind_writes_one_debug_line_and_the_run_goes_on(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    novel = b'{"ev": "novel", "n": 1}\n'
    lines = [b'{"ev": "total", "n": 5}\n', novel, b'{"ev": "advance", "n": 2}\n', novel, b'{"ev": ["file"]}\n']
    stand_in(monkeypatch, [*lines, b'{"ev": "done", "ok": true}\n'])
    caplog.set_level(logging.DEBUG, logger="boltcutter")
    assert list(helper.run(dict(BATCH))) == [dict(total=5), dict(advance=2)]
    assert unknown_kind_lines(caplog) == [
        "boltcutter sent an event of unknown kind 'novel'",
        "boltcutter sent an event of unknown kind ['file']",
    ]


def test_a_known_kind_whose_guard_is_false_is_not_an_unknown_kind(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    lines = [
        b'{"ev": "rate", "bps": 0}\n',
        b'{"ev": "cookie", "url": "https://example.com/", "values": ["a=1"]}\n',
        b'{"ev": "fatal", "message": "first"}\n',
        b'{"ev": "refused", "reason": "box", "message": "second"}\n',
        b'{"ev": "error", "kind": "disk", "message": "third"}\n',
        b'{"ev": "done", "ok": false}\n',
    ]
    worker = stand_in(monkeypatch, lines)
    caplog.set_level(logging.DEBUG, logger="boltcutter")
    events = []
    with pytest.raises(OSError, match="^boltcutter: first$"):
        events.extend(helper.run(dict(BATCH)))
    assert events == [] and worker.closed == 1
    assert unknown_kind_lines(caplog) == []


def partial(save: Path) -> Path:
    return save.with_name(save.name + ".!dev")


@pytest.mark.usefixtures("native")
def test_a_sequential_partial_resumes_and_is_not_split_into_parts(server: RangeServer, tmp_path: Path) -> None:
    save = tmp_path / "out.bin"
    partial(save).write_bytes(PAYLOAD[:1000])
    fetch(server, [save])
    assert server.ranges == ["bytes=1000-"]
    assert digest(save.read_bytes()) == digest(PAYLOAD)
    assert not partial(save).exists()


@pytest.mark.usefixtures("native")
def test_the_leftover_of_a_killed_ranged_download_downloads_again_in_parts(server: RangeServer, tmp_path: Path) -> None:
    save = tmp_path / "out.bin"
    save.write_bytes(bytes(len(PAYLOAD)))
    partial(save).write_bytes(b"")
    fetch(server, [save])
    assert len(set(server.ranges[1:])) >= 2 and None not in server.ranges
    assert digest(save.read_bytes()) == digest(PAYLOAD)
    assert not partial(save).exists()


@pytest.mark.parametrize(
    ("change", "ranged"),
    [
        pytest.param(lambda item, mp: None, True, id="one-url"),
        pytest.param(lambda item, mp: item.update(headers={"Range": "bytes=0-99"}), False, id="range-header"),
        pytest.param(lambda item, mp: item["save_path"].write_bytes(b"x"), False, id="file-exists"),
        pytest.param(lambda item, mp: partial(item["save_path"]).write_bytes(b"x"), False, id="sequential-partial"),
        pytest.param(lambda item, mp: partial(item["save_path"]).write_bytes(b""), True, id="empty-partial"),
        pytest.param(
            lambda item, mp: (item["save_path"].write_bytes(b"x"), partial(item["save_path"]).write_bytes(b"")),
            True,
            id="ranged-leftover",
        ),
        pytest.param(
            lambda item, mp: (item["save_path"].write_bytes(b"x"), partial(item["save_path"]).write_bytes(b"x")),
            True,
            id="save-beside-a-partial",
        ),
        pytest.param(
            lambda item, mp: (
                (item["save_path"].parent / "other").write_bytes(b"x"),
                item["save_path"].symlink_to(item["save_path"].parent / "other"),
                partial(item["save_path"]).write_bytes(b""),
            ),
            False,
            id="link-at-save",
            marks=pytest.mark.skipif(sys.platform == "win32", reason="a symlink needs a privilege on Windows"),
        ),
        pytest.param(lambda item, mp: mp.setattr(helper.dl, "speed_limiter", Ledger(1e6)), False, id="speed-limit"),
    ],
)
def test_the_job_splits_one_url_only_as_requests_would(
    change: Callable[[dict, pytest.MonkeyPatch], object], ranged: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = dict(url="https://cdn.example/0", save_path=tmp_path / "0")
    change(item, monkeypatch)
    assert helper.build_job([item], dict(headers={}), 4, False)["ranged"] is ranged
    assert helper.build_job([item], dict(headers={}), 1, False)["ranged"] is False


def test_a_grant_is_a_tenth_of_a_second_within_its_bounds() -> None:
    assert [helper.grant_size(rate) for rate in (1e3, 1e6, 1e9)] == [16 << 10, 100_000, 1 << 20]


@pytest.mark.parametrize(("rate", "fan_bytes"), [(None, 1 << 20), (1e9, 1 << 20), (2e7, 312_500), (10, 0)])
def test_the_fan_out_under_a_speed_limit_keeps_a_quarter_second_of_it_in_flight(
    rate: float | None, fan_bytes: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(helper.dl, "speed_limiter", Ledger(rate) if rate else None)
    monkeypatch.setattr(helper.dl, "default_max_workers", lambda: 16)
    items = [dict(url=f"https://cdn.example/{i}", save_path=tmp_path / str(i)) for i in range(2)]
    jobs = [helper.build_job(items, dict(headers={}), workers, True) for workers in (1, 16)]
    assert jobs[0]["tuning"] == jobs[1]["tuning"], "a job of another tuning gets new connections"
    assert jobs[0]["tuning"]["fan_bytes"] == fan_bytes


@pytest.mark.usefixtures("native")
def test_a_cancel_stops_the_helper_while_it_waits_for_a_grant(
    server: RangeServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class CancelOnSecond(Ledger):
        def consume(self, n: int) -> None:
            super().consume(n)
            if len(self.taken) == 2:
                DOWNLOAD_CANCELLED.set()

    ledger = CancelOnSecond(1e5)
    monkeypatch.setattr(helper.dl, "speed_limiter", ledger)
    save = tmp_path / "out.bin"
    with pytest.raises(DownloadCancelled):
        fetch(server, [save])
    assert len(ledger.taken) == 2
    assert not save.exists()
