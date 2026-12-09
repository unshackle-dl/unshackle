"""A failure with no HTTP response gets the longer outage budget, and a full disk fails on the first attempt.

A failure that carries an HTTP response keeps the normal MAX_ATTEMPTS budget.
"""

import importlib
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests as rq

from tests.downloaders.one_url import download
from tests.downloaders.test_rnet_session_paths import SESSIONS
from unshackle.core.constants import DOWNLOAD_CANCELLED
from unshackle.core.utilities import get_free_port

dl = importlib.import_module("unshackle.core.downloaders.requests")

BODY = b"\0" * 4096


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, status):
        self.status = status
        self.requests = 0
        super().__init__(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}/a"

    def handle_error(self, request, client_address):
        pass


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def do_GET(self):
        self.server.requests += 1
        body = BODY if self.server.status == 200 else b""
        self.send_response(self.server.status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch):
    DOWNLOAD_CANCELLED.clear()
    monkeypatch.setattr(dl, "RETRY_WAIT", 0)
    yield
    DOWNLOAD_CANCELLED.clear()


@pytest.fixture
def serve():
    servers: list[_Server] = []

    def start(status):
        server = _Server(status)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("make_session", SESSIONS)
def test_no_response_failure_gets_the_outage_budget(tmp_path, make_session):
    port = get_free_port()

    with pytest.raises(Exception) as raised:
        list(download(url=f"http://127.0.0.1:{port}/a", save_path=tmp_path / "a.bin", session=make_session()))

    assert any(f"gave up after {dl.OUTAGE_ATTEMPTS} failed attempts" in note for note in raised.value.__notes__)


def test_status_failure_keeps_the_normal_budget(tmp_path, serve):
    server = serve(503)
    with pytest.raises(rq.HTTPError) as raised:
        list(download(url=server.url, save_path=tmp_path / "a.bin", session=rq.Session()))

    assert server.requests == dl.MAX_ATTEMPTS
    assert not hasattr(raised.value, "error_code")
