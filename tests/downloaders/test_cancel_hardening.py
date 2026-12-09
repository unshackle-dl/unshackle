"""Cancel/abort hardening for the downloader.

A segment batch that starts with a cross-track cancel set must end by raising ``DownloadCancelled``, in adaptive
mode as well as fixed, with no request and no file.
"""

import importlib
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from unshackle.core.constants import DownloadCancelled

dl = importlib.import_module("unshackle.core.downloaders.requests")

pytestmark = pytest.mark.unit

BODY = b"x" * 4096


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        server = self.server
        if server.always_status:
            self.send_response(server.always_status)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        rng = self.headers.get("Range")
        if rng:
            start, end = (int(x) for x in rng.removeprefix("bytes=").split("-"))
            body = BODY[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(BODY)}")
        else:
            body = BODY
            self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if server.gate is not None:
            self.wfile.write(body[:64])
            self.wfile.flush()
            server.started.set()
            server.gate.wait(timeout=10)
            self.wfile.write(body[64:])
        else:
            self.wfile.write(body)

    def log_message(self, *args):  # keep the test output quiet
        pass


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):  # cancelled readers close mid-write
        pass


@pytest.fixture
def server():
    srv = _Server(("127.0.0.1", 0), _Handler)
    srv.always_status = 0
    srv.gate = None
    srv.started = threading.Event()
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    if srv.gate is not None:
        srv.gate.set()
    srv.shutdown()
    thread.join(timeout=5)


@pytest.fixture(autouse=True)
def clear_cancel():
    dl.DOWNLOAD_CANCELLED.clear()
    yield
    dl.DOWNLOAD_CANCELLED.clear()


def url(server: _Server) -> str:
    host, port = server.server_address
    return f"http://{host}:{port}/seg.bin"


@pytest.mark.parametrize("adaptive", [False, True])
def test_cancelled_batch_raises_instead_of_finishing_or_hanging(server, tmp_path, adaptive):
    dl.DOWNLOAD_CANCELLED.set()
    urls = [f"{url(server)}?i={i}" for i in range(40)]
    result: list = []

    def run() -> None:
        try:
            for _ in dl.requests(urls, tmp_path, "{i}.mp4", max_workers=16, adaptive=adaptive):
                pass
            result.append(None)
        except BaseException as exc:  # noqa: BLE001 (the type is the assertion)
            result.append(exc)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout=15)

    assert not worker.is_alive(), "requests() never returned on a cancelled batch"
    assert isinstance(result[0], DownloadCancelled)
    # returning short here would hand the caller an empty segment dir to merge
    assert not list(tmp_path.iterdir())
