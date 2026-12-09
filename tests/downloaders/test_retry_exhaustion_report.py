"""A segment that fails every attempt reports the attempts and the cause on one line."""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tests.downloaders import one_url
from tests.downloaders.one_url import download
from unshackle.commands.dl import dl
from unshackle.core.constants import DOWNLOAD_CANCELLED
from unshackle.core.downloaders.requests import retries_exhausted
from unshackle.core.session import MaxRetriesError, RnetSession, failure_reason

downloader = one_url.dl

SIGNED_URL = "https://cdn.example.invalid/dvt2=exp=1~hmac=deadbeef/seg/40_000.mp4a"
RNET_BROKEN_PIPE = (
    f'is_request error: wreq::Error {{ kind: Request, url: "{SIGNED_URL}", source: hyper::Error(Io, '
    'Custom { kind: BrokenPipe, error: "stream closed because of a broken pipe" }) }'
)


class RequestError(Exception):
    """Stands in for rnet.RequestError, which carries the URL in its text."""


class Hangup(BaseHTTPRequestHandler):
    """Closes each connection without a reply, as a broken pipe does."""

    def log_message(self, *_):
        pass

    def do_GET(self):
        self.close_connection = True


def test_failure_reason_keeps_the_rnet_error_text_and_drops_the_url():
    reason = failure_reason(MaxRetriesError("m", cause=RequestError(RNET_BROKEN_PIPE)))

    assert reason == "RequestError (stream closed because of a broken pipe)"


def test_spent_retries_report_one_line(monkeypatch, tmp_path):
    monkeypatch.setattr(downloader, "RETRY_WAIT", 0)
    monkeypatch.setattr(downloader, "OUTAGE_ATTEMPTS", downloader.MAX_ATTEMPTS)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Hangup)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/seg/40_000.mp4a"
    try:
        with pytest.raises(Exception) as raised:
            list(download(url=url, save_path=tmp_path / "seg", session=RnetSession()))
    finally:
        server.shutdown()
        server.server_close()
        DOWNLOAD_CANCELLED.clear()

    assert retries_exhausted(raised.value)
    assert not retries_exhausted(ValueError("boom"))
    header, line = dl.failure_lines(raised.value)
    assert f"gave up after {downloader.MAX_ATTEMPTS} failed attempts" in line
    assert "\n" not in line
