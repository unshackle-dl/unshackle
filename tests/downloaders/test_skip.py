"""The downloader skips the indices it is told an earlier step already holds."""

from __future__ import annotations

import importlib
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

dl = importlib.import_module("unshackle.core.downloaders.requests")


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.hits[self.path] += 1
        body = self.path.encode() * 10
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.hits = Counter()
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    thread.join(timeout=5)


@pytest.mark.parametrize("skip", [{1}, {0, 2}, {0, 1, 2}, {2, 7}], ids=["middle", "ends", "all", "one-and-unknown"])
def test_skipped_indices_get_no_request_and_count_as_done(server, tmp_path, skip):
    urls = [f"http://127.0.0.1:{server.server_address[1]}/{i}" for i in range(3)]
    events = list(dl.requests(urls, tmp_path, "{i}.mp4", max_workers=2, skip=frozenset(skip)))

    kept = [i for i in range(3) if i not in skip]
    assert sorted(e["file_downloaded"].name for e in events if "file_downloaded" in e) == [f"{i}.mp4" for i in kept]
    assert sorted(p.name for p in tmp_path.iterdir()) == [f"{i}.mp4" for i in kept]
    assert sum(server.hits.values()) == len(kept)
    assert sum(e.get("advance", 0) for e in events) == 3
