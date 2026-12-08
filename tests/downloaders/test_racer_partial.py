"""A segment racer keeps one partial file, ``<seg>.p.!dev`` or ``<seg>.h.!dev``, until the batch claims it."""

import importlib
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from requests import Session

dl = importlib.import_module("unshackle.core.downloaders.requests")

pytestmark = pytest.mark.unit

BODY = b"x" * 4096


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        server = self.server
        rng = self.headers.get("Range")
        server.ranges.append(rng)
        if rng:
            start = int(rng.removeprefix("bytes=").removesuffix("-"))
            if start >= len(BODY):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{len(BODY)}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{len(BODY) - 1}/{len(BODY)}")
            self.send_header("Content-Length", str(len(BODY) - start))
            self.end_headers()
            self.wfile.write(BODY[start:])
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(BODY)))
        self.end_headers()
        if server.gate is not None:
            self.wfile.write(BODY[:64])
            self.wfile.flush()
            server.gate.wait(timeout=10)
            self.wfile.write(BODY[64:])
        else:
            self.wfile.write(BODY)

    def log_message(self, *args):
        pass


class _Server(ThreadingHTTPServer):
    daemon_threads = True


@pytest.fixture
def server():
    srv = _Server(("127.0.0.1", 0), _Handler)
    srv.gate = None
    srv.ranges = []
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


def urls(server: _Server, count: int) -> list[str]:
    host, port = server.server_address
    return [f"http://{host}:{port}/{i}" for i in range(count)]


def wait_for(predicate, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def names(folder: Path) -> set[str]:
    return {p.name for p in folder.iterdir()}


def test_in_flight_segment_has_one_partial_name(server, tmp_path):
    server.gate = threading.Event()
    failure: list[BaseException] = []

    def run() -> None:
        try:
            list(dl.requests(urls=urls(server, 2), output_dir=tmp_path, filename="{i:03d}.bin", max_workers=2))
        except BaseException as exc:
            failure.append(exc)

    worker = threading.Thread(target=run)
    worker.start()
    try:
        wait_for(lambda: len(names(tmp_path)) == 2)
        in_flight = names(tmp_path)
    finally:
        server.gate.set()
        worker.join(timeout=10)

    assert not failure
    assert in_flight == {"000.bin.p.!dev", "001.bin.p.!dev"}
    assert names(tmp_path) == {"000.bin", "001.bin"}
    assert all((tmp_path / name).read_bytes() == BODY for name in ("000.bin", "001.bin"))


@pytest.mark.parametrize("seed", [100, len(BODY)], ids=["partial", "complete"])
def test_in_place_resumes_the_partial_and_keeps_its_name(server, tmp_path, seed):
    partial = tmp_path / "000.bin.p.!dev"
    partial.write_bytes(BODY[:seed])

    events = list(dl.download(urls(server, 1)[0], partial, session=Session(), segmented=True, in_place=True))

    assert server.ranges == [f"bytes={seed}-"]
    assert [e["file_downloaded"] for e in events if "file_downloaded" in e] == [partial]
    assert names(tmp_path) == {partial.name}
    assert partial.read_bytes() == BODY


def test_hedge_loser_leaves_no_file(server, tmp_path, monkeypatch):
    real_download = dl.download
    held: list[tuple[Path, set[str]]] = []

    def slow_primary(**kwargs):
        for event in real_download(**kwargs):
            done = event.get("file_downloaded")
            if done is not None and done.name == "001.bin.p.!dev":
                held.append((done, names(tmp_path)))
                wait_for((tmp_path / "001.bin").exists)
            yield event

    monkeypatch.setattr(dl, "HEDGE_MIN_WAIT", 0.0)
    monkeypatch.setattr(dl, "download", slow_primary)
    list(dl.requests(urls=urls(server, 2), output_dir=tmp_path, filename="{i:03d}.bin", max_workers=3))

    assert held
    done, seen = held[0]
    assert done.name in seen
    assert not any(".!dev.!dev" in name for name in seen)
    assert names(tmp_path) == {"000.bin", "001.bin"}
    assert all((tmp_path / name).read_bytes() == BODY for name in ("000.bin", "001.bin"))
