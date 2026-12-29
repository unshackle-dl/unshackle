"""The boltcutter binary against loopback servers: each HTTP session setting reaches the wire as the session sends it.

Each test runs one batch through requests() and checks what the servers recorded; a setting boltcutter cannot copy
fails the batch.
"""

from __future__ import annotations

import datetime
import functools
import importlib
import re
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import wreq
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID
from requests import Session
from requests.adapters import HTTPAdapter
from requests.auth import HTTPDigestAuth
from requests.exceptions import SSLError

from unshackle.core.api.errors import categorize_exception
from unshackle.core.constants import DOWNLOAD_CANCELLED
from unshackle.core.downloaders import helper
from unshackle.core.remote_protocol import APIErrorCode
from unshackle.core.session import RnetSession
from unshackle.core.utils import sslciphers
from unshackle.core.utils.sslciphers import SSLCiphers

dl = importlib.import_module("unshackle.core.downloaders.requests")
PAYLOAD = b"segment payload " * 64
# BoringSSL has no DHE-RSA-CHACHA20-POLY1305, the one suite of the OpenSSL DEFAULT list it cannot offer
NO_BORINGSSL = {0xCCAA}
# signalling values, not suites: some OpenSSL builds list the renegotiation and fallback SCSV
SCSV = {0x00FF, 0x5600}


def client_hello(data: bytes) -> tuple[list[int], list[bytes]]:
    """The cipher suites and ALPN protocols of a ClientHello handshake message."""
    body = data[4:]
    p = 34
    p += 1 + body[p]
    size = int.from_bytes(body[p : p + 2], "big")
    suites = [int.from_bytes(body[p + 2 + i : p + 4 + i], "big") for i in range(0, size, 2)]
    p += 2 + size
    p += 1 + body[p]
    end = p + 2 + int.from_bytes(body[p : p + 2], "big")
    p += 2
    alpn: list[bytes] = []
    while p < end:
        kind, size = int.from_bytes(body[p : p + 2], "big"), int.from_bytes(body[p + 2 : p + 4], "big")
        p += 4
        q = p + 2
        while kind == 16 and q < p + size:
            alpn.append(body[q + 1 : q + 1 + body[q]])
            q += 1 + body[q]
        p += size
    return suites, alpn


class Recorder(ThreadingHTTPServer):
    """A loopback server of PAYLOAD that records each request, and the ClientHello of each TLS handshake."""

    daemon_threads = True
    block_on_close = False

    def __init__(self, tls: ssl.SSLContext | None = None) -> None:
        super().__init__(("127.0.0.1", 0), RecordHandler)
        self.hits: list[dict[str, Any]] = []
        self.hellos: list[tuple[list[int], list[bytes]]] = []
        self.set_cookie: str | None = None
        self.redirects: dict[str, tuple[str, str | None]] = {}
        self.trickle = False
        self.scheme = "http"
        if tls is not None:
            self.scheme = "https"

            def on_message(
                conn: object, direction: str, version: object, kind: object, msg: object, data: bytes
            ) -> None:
                if direction == "read" and msg == ssl._TLSMessageType.CLIENT_HELLO:  # type: ignore[attr-defined]
                    self.hellos.append(client_hello(data))

            tls._msg_callback = on_message  # type: ignore[attr-defined]
            self.socket = tls.wrap_socket(self.socket, server_side=True)

    @property
    def url(self) -> str:
        return f"{self.scheme}://127.0.0.1:{self.server_address[1]}"

    def handle_error(self, request: object, client_address: object) -> None:
        pass


class RecordHandler(BaseHTTPRequestHandler):
    server: Recorder

    def do_GET(self) -> None:
        srv = self.server
        peer = self.connection.getpeercert() if srv.scheme == "https" else None
        srv.hits.append(
            dict(
                path=self.path,
                authorization=self.headers.get("Authorization"),
                cookie=self.headers.get("Cookie"),
                user_agent=self.headers.get("User-Agent"),
                x_id=self.headers.get("X-Id"),
                accept_encoding=self.headers.get("Accept-Encoding"),
                peer=dict(item[0] for item in peer["subject"]).get("commonName") if peer else None,
            )
        )
        if self.path in srv.redirects:
            location, set_cookie = srv.redirects[self.path]
            self.send_response(302)
            self.send_header("Location", location)
            if set_cookie:
                self.send_header("Set-Cookie", set_cookie)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        if srv.set_cookie and len(srv.hits) == 1:
            self.send_header("Set-Cookie", srv.set_cookie)
        self.send_header("Content-Length", str(len(PAYLOAD)))
        self.end_headers()
        if srv.trickle:
            for i in range(len(PAYLOAD)):
                self.wfile.write(PAYLOAD[i : i + 1])
                self.wfile.flush()
                time.sleep(0.2)
        self.wfile.write(PAYLOAD)

    def log_message(self, *args: object) -> None:
        pass


def name(cn: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def issue(subject: str, key: Any, ca: tuple[x509.Certificate, Any] | None = None, *, server: bool = False) -> Any:
    now = datetime.datetime.now(datetime.UTC)
    issuer_cert, issuer_key = ca if ca else (None, key)
    builder = (
        x509.CertificateBuilder()
        .subject_name(name(subject))
        .issuer_name(issuer_cert.subject if issuer_cert else name(subject))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=ca is None, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), critical=False)
    )
    if ca is None:
        usage = dict.fromkeys(
            ("content_commitment", "key_encipherment", "data_encipherment", "key_agreement", "encipher_only"), False
        )
        builder = builder.add_extension(
            x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True, decipher_only=False, **usage),
            critical=True,
        )
    if server:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(IPv4Address("127.0.0.1"))]), critical=False
        )
    return builder.sign(issuer_key, hashes.SHA256())


def pem(cert: x509.Certificate) -> bytes:
    return cert.public_bytes(serialization.Encoding.PEM)


def key_pem(key: Any, form: serialization.PrivateFormat) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, form, serialization.NoEncryption())


@pytest.fixture(scope="module")
def pki(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    """A test CA, a server certificate for 127.0.0.1 and a client certificate with a PKCS#1 RSA key, all signed by it."""
    folder = tmp_path_factory.mktemp("pki")
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = issue("test CA", ca_key)
    server_key = ec.generate_private_key(ec.SECP256R1())
    client_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    box = SimpleNamespace(
        ca=folder / "ca.pem",
        server=folder / "server.pem",
        server_key=folder / "server.key",
        client=folder / "client.pem",
        client_key=folder / "client.key",
        client_both=folder / "client-both.pem",
        adapter=folder / "adapter.pem",
    )
    box.ca.write_bytes(pem(ca))
    box.server.write_bytes(pem(issue("127.0.0.1", server_key, (ca, ca_key), server=True)))
    box.server_key.write_bytes(key_pem(server_key, serialization.PrivateFormat.PKCS8))
    client = pem(issue("client", client_key, (ca, ca_key)))
    box.client.write_bytes(client)
    box.client_key.write_bytes(key_pem(client_key, serialization.PrivateFormat.TraditionalOpenSSL))
    box.client_both.write_bytes(client + box.client_key.read_bytes())
    adapter_key = ec.generate_private_key(ec.SECP256R1())
    box.adapter.write_bytes(
        pem(issue("adapter", adapter_key, (ca, ca_key))) + key_pem(adapter_key, serialization.PrivateFormat.PKCS8)
    )
    return box


@pytest.fixture
def serve() -> Iterator[Callable[..., Recorder]]:
    """Start Recorders, plain or with a TLS context, and stop them after the test."""
    started: list[Recorder] = []

    def start(tls: ssl.SSLContext | None = None) -> Recorder:
        srv = Recorder(tls)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        started.append(srv)
        return srv

    yield start
    for srv in started:
        srv.shutdown()
        srv.server_close()


def tls_context(pki: SimpleNamespace, client_cert: bool = False) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.set_ciphers("ALL:@SECLEVEL=0")
    ctx.load_cert_chain(pki.server, pki.server_key)
    if client_cert:
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.load_verify_locations(pki.ca)
    return ctx


@pytest.fixture
def no_env_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        monkeypatch.delenv(var, raising=False)
        monkeypatch.delenv(var.lower(), raising=False)


def fetch(make: Callable[[], Any], urls: list[str], tmp_path: Path, **kwargs: Any) -> list[bytes]:
    """Run the batch on a new HTTP session; give the files."""
    out = tmp_path / "out"
    list(dl.requests(urls, out, "{i}.bin", session=make(), max_workers=1, **kwargs))
    return [(out / f"{i}.bin").read_bytes() for i in range(len(urls))]


def outcome(make: Callable[[], Any], url: str, tmp_path: Path) -> str | None:
    """Download url on a new HTTP session; give the error text, or None."""
    try:
        list(dl.requests([url], tmp_path / "out", "{i}.bin", session=make(), max_workers=1))
    except Exception as e:
        return str(e)
    finally:
        DOWNLOAD_CANCELLED.clear()
    return None


@pytest.mark.usefixtures("native", "no_env_proxy")
def test_a_requests_session_sends_params_auth_and_cookies_as_requests_does(
    serve: Callable[..., Recorder], tmp_path: Path
) -> None:
    srv = serve()

    def make() -> Session:
        session = Session()
        session.params = {"token": "a b/c", "n": "1"}
        session.auth = ("user", "pa:ss")
        session.cookies.set("sid", "42", domain="127.0.0.1")
        session.headers["X-Id"] = "7"
        return session

    urls = [f"{srv.url}/seg/0?x=1", f"{srv.url}/seg/1"]
    assert fetch(make, urls, tmp_path) == [PAYLOAD, PAYLOAD]
    by_native = list(srv.hits)
    session = make()
    for url in urls:
        session.get(url, headers={"Accept-Encoding": "identity"})

    assert by_native == srv.hits[2:]
    assert by_native[0]["path"] == "/seg/0?x=1&token=a+b%2Fc&n=1"
    assert by_native[0]["authorization"] == "Basic dXNlcjpwYTpzcw=="
    assert by_native[0]["cookie"] == "sid=42" and by_native[0]["x_id"] == "7"
    assert by_native[0]["accept_encoding"] == "identity"


@pytest.mark.usefixtures("native", "no_env_proxy")
def test_no_session_sends_the_given_headers_cookies_and_proxy(serve: Callable[..., Recorder], tmp_path: Path) -> None:
    proxy = serve()
    urls = ["http://origin.invalid/seg/0", "http://origin.invalid/seg/1"]

    files = fetch(
        lambda: None,
        urls,
        tmp_path,
        headers={"X-Id": "7", "Accept-Encoding": "gzip"},
        cookies={"sid": "42"},
        proxy=proxy.url,
    )

    assert files == [PAYLOAD, PAYLOAD]
    assert [(hit["path"], hit["cookie"], hit["x_id"], hit["accept_encoding"]) for hit in proxy.hits] == [
        (url, "sid=42", "7", "identity") for url in urls
    ]


def rnet_session() -> RnetSession:
    return RnetSession(impersonate=wreq.Profile.Chrome131, max_retries=0)


@pytest.mark.usefixtures("native", "no_env_proxy")
@pytest.mark.parametrize("kind", ["requests", "rnet"])
@pytest.mark.parametrize("no_proxy", [None, "127.0.0.1", "other.example"], ids=["unset", "the-host", "another-host"])
def test_a_proxy_from_the_environment_is_used_unless_no_proxy_names_the_host(
    kind: str, no_proxy: str | None, serve: Callable[..., Recorder], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The origin is a loopback host in each case, so only NO_PROXY decides the route, never a built-in loopback bypass."""
    proxy, origin = serve(), serve()
    for var in ("HTTP_PROXY", "http_proxy"):
        monkeypatch.setenv(var, proxy.url)
    if no_proxy:
        for var in ("NO_PROXY", "no_proxy"):
            monkeypatch.setenv(var, no_proxy)
    url = f"{origin.url}/seg/0"

    assert fetch(Session if kind == "requests" else rnet_session, [url], tmp_path) == [PAYLOAD]

    bypass = no_proxy == "127.0.0.1"
    assert len((origin if bypass else proxy).hits) == 1
    assert len((proxy if bypass else origin).hits) == 0


@pytest.mark.usefixtures("native", "no_env_proxy")
@pytest.mark.parametrize("where", ["session", "environment"])
def test_a_ca_bundle_path_is_the_trust_store(
    where: str, pki: SimpleNamespace, serve: Callable[..., Recorder], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv = serve(tls_context(pki))

    def make() -> Session:
        session = Session()
        if where == "session":
            session.verify = str(pki.ca)
        return session

    if where == "environment":
        monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(pki.ca))

    assert fetch(make, [f"{srv.url}/seg/0"], tmp_path) == [PAYLOAD]
    assert len(srv.hits) == 1


@pytest.mark.usefixtures("native", "no_env_proxy")
def test_without_the_ca_bundle_the_helper_refuses_the_server(
    pki: SimpleNamespace, serve: Callable[..., Recorder], tmp_path: Path
) -> None:
    srv = serve(tls_context(pki))
    started = time.monotonic()

    with pytest.raises(SSLError, match=r"127\.0\.0\.1.*(?i:certificate)") as caught:
        list(dl.requests([f"{srv.url}/seg/0"], tmp_path, "{i}.bin", session=Session(), max_workers=1))
    assert "\n" not in str(caught.value)
    assert categorize_exception(caught.value).error_code == APIErrorCode.NETWORK_ERROR
    assert srv.hits == []
    assert time.monotonic() - started < 5, "a failed handshake spent the outage budget"


@pytest.mark.usefixtures("native", "no_env_proxy")
@pytest.mark.parametrize("one_file", [False, True], ids=["cert-and-key", "one-file"])
def test_a_client_certificate_reaches_a_server_that_requires_one(
    one_file: bool,
    pki: SimpleNamespace,
    serve: Callable[..., Recorder],
    tmp_path: Path,
) -> None:
    srv = serve(tls_context(pki, client_cert=True))

    def make() -> Session:
        session = Session()
        session.verify = str(pki.ca)
        session.cert = str(pki.client_both) if one_file else (str(pki.client), str(pki.client_key))
        return session

    assert fetch(make, [f"{srv.url}/seg/0"], tmp_path) == [PAYLOAD]
    assert [hit["peer"] for hit in srv.hits] == ["client"]


@pytest.mark.usefixtures("native", "no_env_proxy")
@pytest.mark.parametrize("level", [0, 2])
def test_an_ssl_ciphers_adapter_sets_the_cipher_list_of_its_prefix_only(
    level: int, pki: SimpleNamespace, serve: Callable[..., Recorder], tmp_path: Path
) -> None:
    mounted, other = serve(tls_context(pki)), serve(tls_context(pki))

    def make() -> Session:
        session = Session()
        session.verify = str(pki.ca)
        session.mount(f"{mounted.url}/", SSLCiphers(security_level=level))
        return session

    assert fetch(make, [f"{mounted.url}/seg/0", f"{other.url}/seg/1"], tmp_path) == [PAYLOAD, PAYLOAD]
    make().get(f"{mounted.url}/seg/0")
    (native_suites, _), (session_suites, _) = mounted.hellos
    assert [s for s in native_suites if s not in SCSV] == [s for s in session_suites if s not in NO_BORINGSSL | SCSV]
    assert native_suites[:3] == [0x1302, 0x1303, 0x1301]
    ((native_default, _),) = other.hellos
    assert native_default != native_suites


def client_key_pem(pki: SimpleNamespace, password: bytes | None) -> bytes:
    """The test client key as PKCS#8 PEM, encrypted with password when one is given."""
    key = serialization.load_pem_private_key(pki.client_key.read_bytes(), None)
    encryption = serialization.BestAvailableEncryption(password) if password else serialization.NoEncryption()
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, encryption)


def ssl_ciphers_with_cert(pki: SimpleNamespace, folder: Path, password: bytes | None = None) -> SSLCiphers:
    """An SSLCiphers adapter with the test client certificate, loaded from a file that is deleted right after."""
    adapter = SSLCiphers()
    file = folder / "identity.pem"
    file.write_bytes(pki.client.read_bytes() + client_key_pem(pki, password))
    adapter._ssl_context.load_cert_chain(file, password=password)
    file.unlink()
    return adapter


@pytest.mark.parametrize("password", [None, b"secret"], ids=["plain-key", "encrypted-key"])
def test_a_job_carries_the_mount_table_and_the_client_certificate_of_each_ssl_ciphers_adapter(
    password: bytes | None, pki: SimpleNamespace, tmp_path: Path
) -> None:
    session = Session()
    cert, other = ssl_ciphers_with_cert(pki, tmp_path, password), SSLCiphers(security_level=1)
    session.mount("https://auth.example/", cert)
    session.mount("https://auth.example/v2/", cert)
    session.mount("https://cdn.example/", other)
    url = "https://cdn.example/seg/0"

    spec = helper.session_spec(session, urls=[url])
    job = helper.build_job([{"url": url, "save_path": tmp_path / "0.bin"}], spec, 1, False)

    assert job["mounts"] == [(p, 0 if a is cert else 1 if a is other else None) for p, a in session.adapters.items()]
    assert [p for p, _ in job["mounts"]][:3] == [
        "https://auth.example/v2/",
        "https://auth.example/",
        "https://cdn.example/",
    ]
    assert [c[1:] for c in job["ciphers"]] == [
        [0, sslciphers.client_identity(pki.client, pki.client_key)],
        [1, None],
    ]
    assert "ciphers" not in job["segments"][0]


@pytest.mark.usefixtures("native", "no_env_proxy")
def test_an_ssl_ciphers_client_certificate_goes_to_its_prefix_on_each_redirect_hop(
    pki: SimpleNamespace,
    serve: Callable[..., Recorder],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A redirect from a host with no adapter to the host of the adapter and back. Both hosts ask for a client
    certificate and only the adapter host requires one, so each records the certificate it got.
    """
    asks = tls_context(pki, client_cert=True)
    asks.verify_mode = ssl.CERT_OPTIONAL
    plain, secure = serve(asks), serve(tls_context(pki, client_cert=True))
    plain.redirects = {"/a": (f"{secure.url}/b", None)}
    secure.redirects = {"/b": (f"{plain.url}/seg/0", None)}

    def make() -> Session:
        session = Session()
        session.verify = str(pki.ca)
        session.mount(f"{secure.url}/", ssl_ciphers_with_cert(pki, tmp_path))
        return session

    jobs: list[dict[str, Any]] = []
    run = helper.run

    def spy(job: dict[str, Any], session: Any = None) -> Any:
        jobs.append(job)
        return run(job, session)

    monkeypatch.setattr(helper, "run", spy)
    assert fetch(make, [f"{plain.url}/a", f"{secure.url}/seg/1"], tmp_path) == [PAYLOAD, PAYLOAD]

    assert len(jobs) == 1
    for srv, paths, peer in ((plain, ["/a", "/seg/0"], None), (secure, ["/b", "/seg/1"], "client")):
        assert sorted(h["path"] for h in srv.hits) == paths
        assert [h["peer"] for h in srv.hits] == [peer] * 2


@pytest.mark.usefixtures("native", "no_env_proxy")
@pytest.mark.parametrize("adapter_cert", [None, "client_both", "adapter"])
def test_a_session_certificate_goes_on_an_ssl_ciphers_route_unless_the_adapter_loads_another(
    adapter_cert: str | None,
    pki: SimpleNamespace,
    serve: Callable[..., Recorder],
    tmp_path: Path,
) -> None:
    """OpenSSL keeps a second certificate of another key type beside the first, so two different ones fail the batch."""
    srv = serve(tls_context(pki, client_cert=True))

    def make() -> Session:
        session = Session()
        session.verify = str(pki.ca)
        session.cert = str(pki.client_both)
        adapter = SSLCiphers()
        if adapter_cert:
            adapter._ssl_context.load_cert_chain(getattr(pki, adapter_cert))
        session.mount(f"{srv.url}/", adapter)
        return session

    if adapter_cert == "adapter":
        with pytest.raises(helper.Uncopyable, match="other than the session one"):
            helper.session_spec(make(), urls=[f"{srv.url}/seg/0"])
        return
    assert fetch(make, [f"{srv.url}/seg/0"], tmp_path) == [PAYLOAD]
    assert [hit["peer"] for hit in srv.hits] == ["client"]


def test_a_second_different_certificate_leaves_the_context_with_no_identity(pki: SimpleNamespace) -> None:
    context: Any = SSLCiphers()._ssl_context
    context.load_cert_chain(pki.client_both)
    context.load_cert_chain(pki.client_both)
    assert context.identity == sslciphers.client_identity(pki.client_both)
    context.load_cert_chain(pki.adapter)
    assert context.client_cert and context.identity is None


@pytest.mark.parametrize("encrypted", [False, True])
def test_a_password_callback_runs_only_for_an_encrypted_key_and_once(
    encrypted: bool, pki: SimpleNamespace, tmp_path: Path
) -> None:
    calls: list[int] = []

    def password() -> bytes:
        calls.append(1)
        return b"secret"

    key_file = pki.client_key
    if encrypted:
        key_file = tmp_path / "encrypted.key"
        key_file.write_bytes(client_key_pem(pki, b"secret"))
    context: Any = SSLCiphers()._ssl_context
    context.load_cert_chain(pki.client, key_file, password)

    assert calls == ([1] if encrypted else [])
    assert context.identity == sslciphers.client_identity(pki.client, pki.client_key)


def impersonate_option(**options: Any) -> Callable[[], RnetSession]:
    return lambda: RnetSession(
        impersonate=wreq.Emulation(wreq.Profile.Chrome131, **options), verify=False, max_retries=0
    )


@pytest.mark.usefixtures("native", "no_env_proxy")
@pytest.mark.parametrize(
    ("options", "agent"),
    [
        pytest.param({}, "Mozilla", id="defaults"),
        pytest.param(dict(platform=wreq.Platform.Android, http2=False), "Android", id="os"),
        pytest.param(dict(headers=False), None, id="no_headers"),
    ],
)
def test_an_impersonate_option_keeps_its_os_and_skip_flags(
    options: dict[str, Any],
    agent: str | None,
    pki: SimpleNamespace,
    serve: Callable[..., Recorder],
    tmp_path: Path,
) -> None:
    """The Android User-Agent differs in one character: the wreq-util of boltcutter writes a colon after Linux."""
    ctx = tls_context(pki)
    ctx.set_alpn_protocols(["http/1.1"])
    srv = serve(ctx)

    make = impersonate_option(**options)
    assert fetch(make, [f"{srv.url}/seg/0"], tmp_path) == [PAYLOAD]
    make().get(f"{srv.url}/seg/0")

    by_native, by_session = srv.hits
    assert (by_native["user_agent"] or "").replace("(Linux: ", "(Linux; ") == (by_session["user_agent"] or "")
    assert (agent in by_native["user_agent"]) if agent else by_native["user_agent"] is None
    (_, native_alpn), (_, session_alpn) = srv.hellos
    assert native_alpn == session_alpn


@pytest.mark.usefixtures("native", "no_env_proxy")
def test_the_timeout_of_an_rnet_client_limits_a_whole_request(
    serve: Callable[..., Recorder], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv = serve()
    srv.trickle = True
    monkeypatch.setattr(dl, "OUTAGE_ATTEMPTS", 1)
    session = RnetSession(impersonate=wreq.Profile.Chrome131, timeout=1, max_retries=0)
    started = time.monotonic()
    with pytest.raises(Exception, match="(?i)time"):
        list(dl.requests([f"{srv.url}/seg/0"], tmp_path, "{i}.bin", session=session, max_workers=1))
    assert time.monotonic() - started < 5


@pytest.mark.usefixtures("native", "no_env_proxy")
@pytest.mark.parametrize(
    ("make", "sid", "second"),
    [
        pytest.param(Session, True, "sid=42; late=1", id="requests"),
        pytest.param(rnet_session, True, "sid=42", id="rnet-with-a-cookie"),
        pytest.param(rnet_session, False, "late=1", id="rnet"),
    ],
)
def test_a_cookie_a_segment_response_sets_goes_with_the_next_segment_as_the_session_sends_it(
    make: Callable[[], Any],
    sid: bool,
    second: str,
    serve: Callable[..., Recorder],
    tmp_path: Path,
) -> None:
    srv = serve()
    srv.set_cookie = "late=1; Path=/"
    session = make()
    if sid:
        session.cookies.set("sid", "42", domain="127.0.0.1")
    urls = [f"{srv.url}/seg/{i}" for i in range(3)]
    list(dl.requests(urls, tmp_path, "{i}.bin", session=session, max_workers=1))

    assert [hit["cookie"] for hit in srv.hits] == ["sid=42" if sid else None, second, second]


@pytest.mark.usefixtures("native", "no_env_proxy")
@pytest.mark.parametrize(
    ("make", "sid", "set_cookie", "later", "kept_sid"),
    [
        pytest.param(Session, True, "late=1; Path=/", "sid=42; late=1", "42", id="requests"),
        pytest.param(rnet_session, False, "late=1; Path=/", "late=1", None, id="rnet"),
        pytest.param(rnet_session, True, "sid=43; Path=/", "sid=43", "43", id="rnet-rotated"),
        pytest.param(Session, False, "late=caf\xe9; Path=/", "late=caf\xe9", None, id="requests-latin-1"),
    ],
)
def test_the_session_keeps_a_cookie_a_segment_response_set_for_its_next_batch(
    make: Callable[[], Any],
    sid: bool,
    set_cookie: str,
    later: str,
    kept_sid: str | None,
    serve: Callable[..., Recorder],
    tmp_path: Path,
) -> None:
    srv = serve()
    session = make()
    if sid:
        session.cookies.set("sid", "42", domain="127.0.0.1")
    srv.set_cookie = set_cookie
    list(dl.requests([f"{srv.url}/seg/0"], tmp_path / "a", "{i}.bin", session=session, max_workers=1))
    srv.set_cookie = None
    list(dl.requests([f"{srv.url}/seg/1"], tmp_path / "b", "{i}.bin", session=session, max_workers=1))

    assert srv.hits[1]["cookie"] == later
    assert session.cookies.get("sid") == kept_sid


@pytest.mark.usefixtures("native", "no_env_proxy")
@pytest.mark.parametrize(
    ("make", "value", "sent"),
    [
        pytest.param(Session, "caf\xe9", b"c=caf\xe9", id="requests"),
        pytest.param(rnet_session, "caf\xe9", b"c=caf\xc3\xa9", id="rnet"),
        pytest.param(rnet_session, "\u20ac", b"c=\xe2\x82\xac", id="rnet-not-latin-1"),
    ],
)
def test_a_cookie_value_that_is_not_ascii_goes_out_in_the_bytes_of_the_session_kind(
    make: Callable[[], Any], value: str, sent: bytes, serve: Callable[..., Recorder], tmp_path: Path
) -> None:
    """A requests session sends Latin-1 and an RnetSession sends UTF-8; the server reads the header as Latin-1."""
    srv = serve()
    srv.set_cookie = "late=caf\xe9; Path=/"
    session = make()
    session.cookies.set("c", value, domain="127.0.0.1")
    session.headers["X-Id"] = b"caf\xe9" if make is Session else "7"
    urls = [f"{srv.url}/seg/{i}" for i in range(2)]
    list(dl.requests(urls, tmp_path, "{i}.bin", session=session, max_workers=1))

    assert srv.hits[0]["cookie"].encode("latin-1") == sent
    assert srv.hits[0]["x_id"] == ("caf\xe9" if make is Session else "7")
    if make is Session:
        assert cookie_set(srv.hits[1]) == ["c=caf\xe9", "late=caf\xe9"]


@pytest.mark.usefixtures("native", "no_env_proxy")
def test_a_requests_session_refuses_a_cookie_value_that_latin_1_cannot_hold(
    serve: Callable[..., Recorder], tmp_path: Path
) -> None:
    srv = serve()
    session = Session()
    session.cookies.set("c", "\u20ac", domain="127.0.0.1")
    try:
        with pytest.raises(ValueError, match="Cookie"):
            list(dl.requests([f"{srv.url}/seg/0"], tmp_path, "{i}.bin", session=session, max_workers=1))
    finally:
        DOWNLOAD_CANCELLED.clear()
    assert srv.hits == []


def cookie_set(hit: dict[str, Any]) -> list[str]:
    """The cookies of a request in name order: the jar of the helper does not keep the order of requests."""
    return sorted(hit["cookie"].split("; ")) if hit["cookie"] else []


def chain(srv: Recorder, hops: int) -> str:
    """A redirect chain of hops to PAYLOAD; gives its first URL."""
    for n in range(hops, 0, -1):
        srv.redirects[f"/r/{n}"] = (f"{srv.url}/r/{n - 1}", None)
    return f"{srv.url}/r/{hops}"


@pytest.mark.usefixtures("native", "no_env_proxy")
@pytest.mark.parametrize(
    ("make", "limit"),
    [pytest.param(Session, 30, id="requests"), pytest.param(rnet_session, 9, id="rnet")],
)
@pytest.mark.parametrize("over", [0, 1], ids=["at-the-limit", "past-it"])
def test_a_redirect_chain_ends_where_the_session_kind_ends_it(
    make: Callable[[], Any],
    limit: int,
    over: int,
    serve: Callable[..., Recorder],
    tmp_path: Path,
) -> None:
    srv = serve()
    url = chain(srv, limit + over)

    assert (outcome(make, url, tmp_path) is not None) is bool(over)
    assert len(srv.hits) == limit + 1


@pytest.mark.usefixtures("native", "no_env_proxy")
@pytest.mark.parametrize(
    ("make", "hop_cookie"),
    [pytest.param(Session, "hop=1; Path=/", id="requests"), pytest.param(rnet_session, None, id="rnet")],
)
def test_a_redirect_to_another_host_sends_the_session_cookies_of_that_host(
    make: Callable[[], Any],
    hop_cookie: str | None,
    serve: Callable[..., Recorder],
    tmp_path: Path,
) -> None:
    """127.0.0.1 and localhost are two hosts of one loopback server: the chain leaves the cookie host and comes back."""
    srv = serve()
    other = srv.url.replace("127.0.0.1", "localhost")
    srv.redirects = {"/a": (f"{other}/b", hop_cookie), "/b": (f"{srv.url}/seg", None)}
    session = make()
    session.cookies.set("sid", "42", domain="127.0.0.1")
    list(dl.requests([f"{srv.url}/a"], tmp_path, "{i}.bin", session=session, max_workers=1))

    assert [(hit["path"], cookie_set(hit)) for hit in srv.hits] == [
        ("/a", ["sid=42"]),
        ("/b", []),
        ("/seg", ["hop=1", "sid=42"] if hop_cookie else ["sid=42"]),
    ]
    assert session.cookies.get("hop") == ("1" if hop_cookie else None)


@pytest.mark.usefixtures("native", "no_env_proxy")
def test_a_redirect_to_a_host_without_a_dot_sends_the_cookie_the_jar_keeps_for_it(
    serve: Callable[..., Recorder], tmp_path: Path
) -> None:
    """The cookie jar of requests keeps a cookie that localhost set under the domain localhost.local."""
    srv = serve()
    srv.redirects = {"/a": (f"{srv.url.replace('127.0.0.1', 'localhost')}/seg", None)}
    session = Session()
    session.cookies.set("lc", "1", domain="localhost.local", path="/")
    list(dl.requests([f"{srv.url}/a"], tmp_path, "{i}.bin", session=session, max_workers=1))

    assert [(hit["path"], hit["cookie"]) for hit in srv.hits] == [("/a", None), ("/seg", "lc=1")]


@pytest.mark.usefixtures("native", "no_env_proxy")
def test_a_requests_session_builds_the_cookie_and_authorization_of_each_redirect_hop(
    serve: Callable[..., Recorder], tmp_path: Path
) -> None:
    """A hop gets the cookies of its own host, those an earlier hop set and those with no domain, never the Cookie
    header of the HTTP session; Authorization stays on the same host only."""
    srv = serve()
    other = srv.url.replace("127.0.0.1", "localhost")
    srv.redirects = {"/a": (f"{srv.url}/b", "hop=1; Path=/"), "/b": (f"{other}/seg", None)}

    def make() -> Session:
        session = Session()
        session.cookies.set("sid", "42", domain="127.0.0.1")
        session.cookies.set("any", "7")
        session.headers["Cookie"] = "manual=1"
        session.auth = ("user", "secret")
        return session

    fetch(make, [f"{srv.url}/a"], tmp_path)

    assert [(hit["path"], cookie_set(hit), bool(hit["authorization"])) for hit in srv.hits] == [
        ("/a", ["manual=1"], True),
        ("/b", ["any=7", "hop=1", "sid=42"], True),
        ("/seg", ["any=7"], False),
    ]


@pytest.mark.usefixtures("native", "no_env_proxy")
def test_an_expired_cookie_of_a_requests_session_stays_out(serve: Callable[..., Recorder], tmp_path: Path) -> None:
    srv = serve()

    def make() -> Session:
        session = Session()
        session.cookies.set("old", "1", domain="127.0.0.1", expires=1)
        return session

    fetch(make, [f"{srv.url}/seg/0"], tmp_path)

    assert [hit["cookie"] for hit in srv.hits] == [None]


# cryptography refuses to sign with SHA-1, so this P-256 chain was made once with the openssl CLI: a CA, and a leaf
# for 127.0.0.1 that the CA signed with ecdsa-with-SHA1. Both are valid until 2126.
SHA1_CA = b"""-----BEGIN CERTIFICATE-----
MIIBjDCCATGgAwIBAgIUbE6LleLhW7guj9mFtXw0eW3QKIQwCgYIKoZIzj0EAwIw
EjEQMA4GA1UEAwwHd2VhayBDQTAgFw0yNjEyMDcyMDI2NTdaGA8yMTI2MTExMzIw
MjY1N1owEjEQMA4GA1UEAwwHd2VhayBDQTBZMBMGByqGSM49AgEGCCqGSM49AwEH
A0IABF04Bbgg4ezWE0AGXWL3nmQcRzrd31BrthgiE2TF84DCXXpp4PINwPdyWE9Y
UgPLV8MX0GUE+kTkSI3aMMCGg56jYzBhMB8GA1UdIwQYMBaAFOkq5nk5Chd3hA3k
2KpF0Vz4o6hvMA8GA1UdEwEB/wQFMAMBAf8wDgYDVR0PAQH/BAQDAgEGMB0GA1Ud
DgQWBBTpKuZ5OQoXd4QN5NiqRdFc+KOobzAKBggqhkjOPQQDAgNJADBGAiEA9mZ7
+6Fs02bg43st9e/D9FDCRFVJ7XHrc3/J8+pnh78CIQDco2jN/t2HNd3oTPUOIuFL
iHyfI+KEMglQqOV6z2RkKQ==
-----END CERTIFICATE-----
"""
SHA1_LEAF = b"""-----BEGIN CERTIFICATE-----
MIIBsDCCAVegAwIBAgIUSU1MjUoIG40mYlFHrDjE5i2Xl6wwCQYHKoZIzj0EATAS
MRAwDgYDVQQDDAd3ZWFrIENBMCAXDTI2MTIwNzIwMjY1N1oYDzIxMjYxMTEzMjAy
NjU3WjAUMRIwEAYDVQQDDAkxMjcuMC4wLjEwWTATBgcqhkjOPQIBBggqhkjOPQMB
BwNCAARVyO0GxNhnByVm5BgQuJfnjSgRZPu+xuSVE7VeFk69/Eu68EvyUndXkNpT
twvjrrnQwQ9CI+nJEnd1vHQiEgUFo4GHMIGEMA8GA1UdEQQIMAaHBH8AAAEwDAYD
VR0TAQH/BAIwADAOBgNVHQ8BAf8EBAMCB4AwEwYDVR0lBAwwCgYIKwYBBQUHAwEw
HwYDVR0jBBgwFoAU6SrmeTkKF3eEDeTYqkXRXPijqG8wHQYDVR0OBBYEFDHxnTNj
Yv9uNnnqMrPHrxViM1iRMAkGByqGSM49BAEDSAAwRQIgIUI4lSeAij+mhVbvqc4R
NIm81q7JBaf8YySHGweyPQcCIQCuZmeqNG5q0MIOIgaNpn5V2pOq4V8/RZ8Agejv
HQvCyQ==
-----END CERTIFICATE-----
"""
SHA1_LEAF_KEY = b"""-----BEGIN PRIVATE KEY-----
MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgbSdFBhQ2XYdAzxAI
k9fw6cxC+f3VEIRX7pO65HFkJGehRANCAARVyO0GxNhnByVm5BgQuJfnjSgRZPu+
xuSVE7VeFk69/Eu68EvyUndXkNpTtwvjrrnQwQ9CI+nJEnd1vHQiEgUF
-----END PRIVATE KEY-----
"""


def weak_server(tmp_path: Path, weakness: str) -> tuple[ssl.SSLContext, Path]:
    """A TLS context for 127.0.0.1 and its CA file: a self-signed 1024-bit RSA certificate, or the SHA-1 chain."""
    ca, chain, key_file = tmp_path / "weak-ca.pem", tmp_path / "weak.pem", tmp_path / "weak.key"
    if weakness == "small-key":
        key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
        now = datetime.datetime.now(datetime.UTC)
        cert = (
            x509.CertificateBuilder()
            .subject_name(name("127.0.0.1"))
            .issuer_name(name("127.0.0.1"))
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(IPv4Address("127.0.0.1"))]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256())
        )
        ca.write_bytes(pem(cert))
        chain.write_bytes(pem(cert))
        key_file.write_bytes(key_pem(key, serialization.PrivateFormat.PKCS8))
    else:
        ca.write_bytes(SHA1_CA)
        chain.write_bytes(SHA1_LEAF)
        key_file.write_bytes(SHA1_LEAF_KEY)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.set_ciphers("ALL:@SECLEVEL=0")
    ctx.load_cert_chain(chain, key_file)
    return ctx, ca


@pytest.mark.usefixtures("native", "no_env_proxy")
@pytest.mark.parametrize(
    ("weakness", "level", "refused"),
    [
        pytest.param("small-key", None, True, id="small-key-default-context"),
        pytest.param("small-key", 1, False, id="small-key-ssl-ciphers-level-1"),
        pytest.param("small-key", 2, True, id="small-key-ssl-ciphers-level-2"),
        pytest.param("sha1", 1, True, id="sha1-ssl-ciphers-level-1"),
        pytest.param("sha1", 0, False, id="sha1-ssl-ciphers-level-0"),
    ],
)
def test_a_security_level_refuses_a_certificate_below_its_minimum_as_openssl_does(
    weakness: str,
    level: int | None,
    refused: bool,
    serve: Callable[..., Recorder],
    tmp_path: Path,
) -> None:
    ctx, ca = weak_server(tmp_path, weakness)
    srv = serve(ctx)

    def make() -> Session:
        session = Session()
        session.verify = str(ca)
        if level is not None:
            session.mount(f"{srv.url}/", SSLCiphers(security_level=level))
        return session

    error = outcome(make, f"{srv.url}/seg/0", tmp_path)

    assert (error is not None) is refused
    if refused:
        reason = "key too weak" if weakness == "small-key" else "digest algorithm too weak"
        assert reason in str(error) and "127.0.0.1" in str(error)


def signing_auth(request: Any) -> Any:
    request.headers["X-Signed"] = str(time.monotonic_ns())
    return request


class Wrapped(HTTPAdapter):
    pass


def unusable_cert_in_context(session: Session) -> None:
    adapter = SSLCiphers()
    key = ec.generate_private_key(ec.SECP256K1())
    folder = Path(tempfile.mkdtemp())
    (folder / "c.pem").write_bytes(pem(issue("client", key)) + key_pem(key, serialization.PrivateFormat.PKCS8))
    adapter._ssl_context.load_cert_chain(folder / "c.pem")
    session.mount("https://auth.example/", adapter)


def uncopyable(reason: str) -> Any:
    """pytest.raises for the Uncopyable of session_spec, with its reason."""
    return pytest.raises(helper.Uncopyable, match=f"^boltcutter cannot run the batch: .*{re.escape(reason)}")


@pytest.mark.parametrize(
    ("setting", "reason"),
    [
        pytest.param(lambda s: setattr(s, "auth", HTTPDigestAuth("u", "p")), "changes the request", id="digest-auth"),
        pytest.param(
            lambda s: s.mount("https://cdn.example/", Wrapped()),
            "Wrapped on https://cdn.example/ cannot be copied",
            id="adapter",
        ),
        pytest.param(lambda s: setattr(s, "auth", signing_auth), "changes the request", id="signing-auth"),
        pytest.param(unusable_cert_in_context, "cannot use the secp256k1 client key", id="ssl-ciphers-cert"),
    ],
)
def test_a_setting_boltcutter_cannot_copy_fails_the_batch(setting: Callable[[Session], object], reason: str) -> None:
    session = Session()
    urls = ["https://cdn.example/seg/0"]
    helper.session_spec(session, urls=urls)
    setting(session)
    with uncopyable(reason):
        helper.session_spec(session, urls=urls)


def test_an_item_with_a_request_argument_other_than_headers_and_proxies_fails_the_batch() -> None:
    url = "https://cdn.example/seg/0"
    helper.session_spec(Session(), urls=[url, {"url": url, "headers": {"Range": "bytes=0-1"}}])
    with uncopyable("an item passes params"):
        helper.session_spec(Session(), urls=[url, {"url": url, "params": {"a": "1"}}])


@pytest.mark.usefixtures("native", "no_env_proxy")
def test_a_guard_auth_runs_on_each_request_and_a_refusing_one_fails_the_batch(
    serve: Callable[..., Recorder], tmp_path: Path
) -> None:
    srv = serve()
    calls: list[str] = []
    refuse = False

    def guard(request: Any) -> Any:
        if refuse:
            raise PermissionError("account suspended")
        calls.append(str(request.url))
        return request

    def make() -> Session:
        session = Session()
        session.auth = guard
        return session

    helper.session_spec(make(), urls=[f"{srv.url}/seg/0"])
    calls.clear()
    assert fetch(make, [f"{srv.url}/seg/0", f"{srv.url}/seg/1"], tmp_path) == [PAYLOAD, PAYLOAD]
    # once for the guard probe and once as build_job prepares it; the first URL once more for the hook probe
    assert [calls.count(f"{srv.url}/seg/{i}") for i in (0, 1)] == [3, 2]
    refuse = True
    hits = len(srv.hits)
    with pytest.raises(PermissionError, match="^account suspended$"):
        list(dl.requests([f"{srv.url}/seg/2"], tmp_path / "refused", "{i}.bin", session=make(), max_workers=1))
    assert len(srv.hits) == hits


def test_an_auth_that_signs_only_some_urls_fails_a_batch_with_one() -> None:
    def sign_media(request: Any) -> Any:
        if "/sig/" in str(request.url):
            request.headers["X-Sig"] = str(time.monotonic_ns())
        return request

    session = Session()
    session.auth = sign_media
    helper.session_spec(session, urls=["https://cdn.example/seg/0"])
    with uncopyable("the auth function changes the request for a URL of the batch"):
        helper.session_spec(session, urls=["https://cdn.example/seg/0", {"url": "https://cdn.example/sig/1"}])
    with uncopyable("no batch URL to check the auth function on"):
        helper.session_spec(session)


def test_a_guard_auth_that_refuses_other_hosts_runs_on_the_helper_for_a_batch_on_its_host() -> None:
    def cdn_only(request: Any) -> Any:
        if not str(request.url).startswith("https://cdn.example/"):
            raise PermissionError("not the CDN")
        return request

    session = Session()
    session.auth = cdn_only
    assert (
        helper.session_spec(session, urls=["https://cdn.example/seg/0", "https://cdn.example/seg/1"])["session"]
        is session
    )


def test_a_session_class_that_overrides_how_it_sends_fails_the_batch() -> None:
    from unshackle.core.service import TimeoutSession

    class Signed(Session):
        def send(self, request: Any, **kwargs: Any) -> Any:
            request.headers["X-Sent"] = "1"
            return super().send(request, **kwargs)

    class Tokened(TimeoutSession):
        def get(self, url: Any, **kwargs: Any) -> Any:
            return super().get(f"{url}?token=1", **kwargs)

    class Keeps(Session):
        def should_strip_auth(self, old_url: str, new_url: str) -> bool:
            return False

    wrapped = Session()
    wrapped.send = lambda request, **kwargs: Session.send(wrapped, request, **kwargs)  # type: ignore[method-assign]
    urls = ["https://cdn.example/seg/0"]
    for session, reason in (
        (Signed(), "the HTTP session Signed overrides send()"),
        (Tokened(), "the HTTP session Tokened overrides get()"),
        (Keeps(), "the HTTP session Keeps overrides should_strip_auth()"),
        (wrapped, "the HTTP session replaces send()"),
    ):
        with uncopyable(reason):
            helper.session_spec(session, urls=urls)
    helper.session_spec(TimeoutSession(), urls=urls)


def test_an_rnet_session_that_wraps_how_it_sends_fails_the_batch() -> None:
    class Sub(RnetSession):
        def request(self, method: str, url: str, **kwargs: Any) -> Any:
            return super().request(method, url, **kwargs)

    wrapped = RnetSession(impersonate=wreq.Profile.Chrome131)
    inner = wrapped.request
    wrapped.request = lambda method, url, **kwargs: inner(method, url, **kwargs)  # type: ignore[method-assign]
    urls = ["https://cdn.example/seg/0"]
    helper.session_spec(RnetSession(impersonate=wreq.Profile.Chrome131), urls=urls)
    with uncopyable("the HTTP session Sub overrides request()"):
        helper.session_spec(Sub(impersonate=wreq.Profile.Chrome131), urls=urls)
    with uncopyable("the HTTP session replaces request()"):
        helper.session_spec(wrapped, urls=urls)


def test_an_auth_that_reads_the_item_headers_or_the_cookies_fails_the_batch() -> None:
    def sign_ranges(request: Any) -> Any:
        if "Range" in request.headers:
            request.headers["X-Sig"] = str(time.monotonic_ns())
        return request

    def csrf(request: Any) -> Any:
        token = SimpleCookie(request.headers.get("Cookie", "")).get("csrf")
        if token is not None:
            request.headers["X-CSRF"] = token.value
        return request

    session = Session()
    session.auth = sign_ranges
    helper.session_spec(session, urls=["https://cdn.example/seg/0"])
    with uncopyable("the auth function changes the request"):
        helper.session_spec(session, urls=[{"url": "https://cdn.example/f", "headers": {"Range": "bytes=0-9"}}])
    session = Session()
    session.auth = csrf
    helper.session_spec(session, urls=["https://cdn.example/seg/0"])
    session.cookies.set("csrf", "tok123", domain="cdn.example")
    with uncopyable("the auth function changes the request"):
        helper.session_spec(session, urls=["https://cdn.example/seg/0"])


@pytest.mark.usefixtures("native", "no_env_proxy")
def test_a_ca_folder_of_hashed_files_is_the_trust_store(
    pki: SimpleNamespace, serve: Callable[..., Recorder], tmp_path: Path
) -> None:
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("no openssl to name the CA file by its subject hash")
    run = subprocess.run(  # noqa: S603 - a fixed command on a test file
        [openssl, "x509", "-hash", "-noout", "-in", str(pki.ca)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    folder = tmp_path / "certs"
    folder.mkdir()
    (folder / f"{run.stdout.strip()}.0").write_bytes(pki.ca.read_bytes())
    srv = serve(tls_context(pki))

    def make() -> Session:
        session = Session()
        session.verify = str(folder)
        return session

    assert fetch(make, [f"{srv.url}/seg/0"], tmp_path) == [PAYLOAD]


def test_an_impersonate_option_made_without_its_arguments_fails_the_batch() -> None:
    with uncopyable("the impersonate setting Emulation keeps no readable preset"):
        helper.session_spec(RnetSession(impersonate=wreq.Emulation.random()))


@pytest.mark.usefixtures("native", "no_env_proxy")
def test_a_preset_that_boltcutter_does_not_know_fails_the_batch_in_one_line_with_its_name(
    serve: Callable[..., Recorder], tmp_path: Path
) -> None:
    """Every preset of wreq is here, so a new one that boltcutter lacks changes the list."""
    srv = serve()
    unknown = {}
    for name in (name for name in dir(wreq.Profile) if name[0].isupper()):
        make = functools.partial(RnetSession, impersonate=getattr(wreq.Profile, name))
        try:
            fetch(make, [f"{srv.url}/seg/0"], tmp_path / name)
        except OSError as error:
            unknown[name] = str(error)

    assert unknown == {
        name: f"boltcutter: unknown emulation profile {helper.emulation_name(name)}"
        for name in ("Chrome150", "Chrome151", "Chrome152", "Chrome153", "Chrome154", "Firefox152")
    }


ONLY_B = "machine 127.0.0.1 login u password p\n"
BOTH = ONLY_B + "machine localhost login a password q\n"
A, B = "http://localhost:{port}", "http://127.0.0.1:{port}"


@pytest.mark.usefixtures("native", "no_env_proxy")
@pytest.mark.parametrize(
    ("netrc", "url", "redirects", "options", "want"),
    [
        pytest.param(ONLY_B, A, {"/h": B + "/end"}, {}, [None, "Basic dTpw"], id="new-host-entry"),
        pytest.param(
            BOTH, A, {"/h": B + "/m", "/m": A + "/end"}, {}, ["Basic YTpx", "Basic dTpw", "Basic YTpx"], id="both-hosts"
        ),
        pytest.param("default login d password p\n", A, {"/h": B + "/end"}, {}, ["Basic ZDpw"] * 2, id="default-entry"),
        pytest.param(
            BOTH, A, {"/h": A + "/end"}, {"auth": ("s", "s")}, ["Basic czpz", "Basic YTpx"], id="session-auth"
        ),
        pytest.param("", A, {"/h": "http://x:y@127.0.0.1:{port}/end"}, {}, [None, None], id="userinfo-in-location"),
        pytest.param("", "http://x:y@localhost:{port}", {}, {"auth": ("s", "s")}, ["Basic czpz"], id="userinfo-in-url"),
        pytest.param(
            'machine 127.0.0.1 login "" account acc password p\n',
            A,
            {"/h": B + "/end"},
            {},
            [None, "Basic YWNjOnA="],
            id="account",
        ),
        pytest.param("machine 127.0.0.1 login u\n", A, {"/h": B + "/end"}, {}, [None, "Basic dTo="], id="no-password"),
        pytest.param(ONLY_B, A, {"/h": B + "/end"}, {"trust_env": False}, [None, None], id="trust-env-off"),
    ],
)
def test_a_redirect_hop_takes_the_netrc_login_of_its_host_as_requests_does(
    netrc: str,
    url: str,
    redirects: dict[str, str],
    options: dict[str, Any],
    want: list[str | None],
    serve: Callable[..., Recorder],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One server under two host names, localhost and 127.0.0.1, so that a hop can go to a new host."""
    srv = serve()
    port = srv.server_address[1]
    srv.redirects = {path: (to.format(port=port), None) for path, to in redirects.items()}
    rc = tmp_path / "netrc"
    rc.write_text(netrc)
    monkeypatch.setenv("NETRC", str(rc))
    first = url.format(port=port) + "/h"

    def make() -> Session:
        session = Session()
        session.auth = options.get("auth")
        session.trust_env = options.get("trust_env", True)
        return session

    assert fetch(make, [first], tmp_path) == [PAYLOAD]
    by_native = [(h["path"], h["authorization"]) for h in srv.hits]
    srv.hits.clear()
    make().get(first, headers={"Accept-Encoding": "identity"})

    assert by_native == [(h["path"], h["authorization"]) for h in srv.hits]
    assert [auth for _, auth in by_native] == want
