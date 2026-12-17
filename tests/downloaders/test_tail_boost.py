"""Tail-boost success-path invariants.

Pins the tail-boost engage path of a batch: when idle workers outnumber the segments not started, a running segment
whose response shows it is big and takes ranges is handed to intra-segment byte-range parts written into a
pre-truncated ``.tp.!dev`` target, finalized by the last part worker via os.replace; its first request stops and
deletes its partial. The invariants:

- a boosted segment's final file is byte-identical to the served content, every
  segment reports exactly one advance=1 (part-mode byte advances are swallowed), and
  a clean run leaves no ``.!dev`` / ``.tp.!dev`` strays;
- finalize is last-part-wins: on success save_path exists and the ``.tp.!dev`` target
  is gone;
- a failed part puts its segment back on the normal single-worker path, without aborting
  the sibling segments or the track; a server that refuses the ranges it announced still
  sends the whole segment.

Determinism: with ``max_workers`` < segment count <= 2*max_workers, the leading ``max_workers`` segments run first
with no idle worker, and the trailing few start once they finish, with idle workers beside them. A whole body
comes 0.5 s after its head and then trickles, so the takeover comes early in it, while a ranged part comes at once.
Module timing/size constants are lowered via monkeypatch; boltcutter reads them from the job that the batch sends.
"""

import importlib
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

dl = importlib.import_module("unshackle.core.downloaders.requests")

BODY = bytes((i * 7 + 11) % 256 for i in range(65536))  # 64 KiB, distinctive, range-sliceable

# lowered so a 64 KiB segment clears the min and splits into several 16 KiB parts
BOOST_MIN = 16384
BOOST_PART = 16384

MAX_WORKERS = 6
SEG_COUNT = 8  # > MAX_WORKERS and <= 2*MAX_WORKERS: leaders 0-5 submit, tail 6,7 boost


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        server = self.server
        rng = self.headers.get("Range")
        with server.lock:
            server.requests.append((self.path, rng))
        if rng and rng.startswith("bytes="):
            start_s, _, end_s = rng[len("bytes=") :].partition("-")
            start = int(start_s)
            end = int(end_s) if end_s else len(BODY) - 1
            if server.deny_offset_ranges and start > 0:
                # every non-leading window is refused for good (expired token, geo block)
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if server.break_offset_ranges and start > 0:
                # every non-leading window answers 200 with the whole body: part-mode's 206
                # check fails, but 200 is not permanent, so the segment goes back on the
                # normal single-worker path
                self.send_response(200)
                self.send_header("Content-Length", str(len(BODY)))
                self.end_headers()
                self.wfile.write(BODY)
                return
            body = BODY[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(BODY)}")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(200)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(BODY)))
        self.end_headers()
        for at in range(0, len(BODY), 4096):
            time.sleep(0.02 if at else 0.5)
            try:
                self.wfile.write(BODY[at : at + 4096])
            except OSError:
                return

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.lock = threading.Lock()
    srv.requests = []
    srv.break_offset_ranges = False
    srv.deny_offset_ranges = False
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    thread.join(timeout=5)


@pytest.fixture(autouse=True)
def clean_cancel():
    # a failing batch sets the process-global cancel; keep tests independent
    dl.DOWNLOAD_CANCELLED.clear()
    yield
    dl.DOWNLOAD_CANCELLED.clear()


@pytest.fixture(autouse=True)
def boost_constants(monkeypatch):
    monkeypatch.setattr(dl, "TAIL_BOOST_MIN_SEGMENT_SIZE", BOOST_MIN)
    monkeypatch.setattr(dl, "TAIL_BOOST_PART_SIZE", BOOST_PART)


def url(srv, path):
    return f"http://127.0.0.1:{srv.server_address[1]}{path}"


def seg_urls(srv):
    return [{"url": url(srv, f"/seg{i}.bin")} for i in range(SEG_COUNT)]


def run(srv, tmp_path, urls):
    advances = 0
    for ev in dl.requests(urls, output_dir=tmp_path, filename="seg_{i:04}.bin", max_workers=MAX_WORKERS):
        a = ev.get("advance")
        if a:
            advances += a
    return sorted(tmp_path.glob("seg_*.bin")), advances


def ranged_counts(srv):
    with srv.lock:
        reqs = list(srv.requests)
    counts: dict[str, int] = {}
    for path, rng in reqs:
        if rng:
            counts[path] = counts.get(path, 0) + 1
    return counts


def boost_engaged(srv):
    # a boosted path sees >=2 part windows; a normal segment sees no Range
    return any(n > 1 for n in ranged_counts(srv).values())


def test_tail_boost_split_produces_byte_identical_segment(server, tmp_path):
    files, advances = run(server, tmp_path, seg_urls(server))

    assert boost_engaged(server), "tail boost never engaged; test would silently cover the normal path"
    assert len(files) == SEG_COUNT
    assert all(f.read_bytes() == BODY for f in files)
    # part-mode byte advances are swallowed; each segment reports exactly one advance=1
    assert advances == SEG_COUNT
    # a clean run renames every target into place, so no partial/part strays survive
    assert not list(tmp_path.glob("*.!dev"))
    assert not list(tmp_path.glob("*.tp.!dev"))


def test_tail_boost_part_failure_falls_back_to_normal_path(server, tmp_path, monkeypatch):
    server.break_offset_ranges = True  # every part window past the first fails, but not for good
    monkeypatch.setattr(dl, "RETRY_WAIT", 0.01)

    files, advances = run(server, tmp_path, seg_urls(server))

    assert boost_engaged(server), "tail boost never engaged; the fallback path is untested"
    # a transient part failure returns the segment to the normal path instead of killing the track
    assert len(files) == SEG_COUNT
    assert all(f.read_bytes() == BODY for f in files)
    # one advance per segment: a requeued segment must not be counted twice
    assert advances == SEG_COUNT
    assert not dl.DOWNLOAD_CANCELLED.is_set()
    assert not list(tmp_path.glob("*.!dev"))
    assert not list(tmp_path.glob("*.tp.!dev"))


def test_tail_boost_refused_ranges_fall_back_to_the_whole_segment(server, tmp_path, monkeypatch):
    server.deny_offset_ranges = True  # every part window past the first is a 403
    monkeypatch.setattr(dl, "RETRY_WAIT", 0.01)

    files, advances = run(server, tmp_path, seg_urls(server))

    assert boost_engaged(server), "tail boost never engaged; the refusal path is untested"
    assert len(files) == SEG_COUNT
    assert all(f.read_bytes() == BODY for f in files)
    assert advances == SEG_COUNT
    assert not list(tmp_path.glob("*.!dev"))
