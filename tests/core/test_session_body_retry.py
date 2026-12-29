"""WreqSession.request retries a response whose body ends before its Content-Length."""

import socket
import threading

import pytest
import wreq

from unshackle.core.session import MaxRetriesError, WreqSession
from unshackle.core.utils.bitrate import Segment, probe_size, ranged_get

pytestmark = pytest.mark.unit

WHOLE = b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: 8\r\n\r\n{"a": 1}'
CUT = b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: 1000\r\n\r\n{"a": 1'
CUT_403 = b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 222\r\n\r\n"
NO_HEAD = b"HTTP/1.1 405 Method Not Allowed\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"


@pytest.fixture
def server():
    """A loopback server that answers each connection with the next reply of ``plan``, then with CUT."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    plan: list[bytes] = []
    hits: list[int] = []

    def serve() -> None:
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            with conn:
                conn.recv(65536)
                reply = plan[len(hits)] if len(hits) < len(plan) else CUT
                hits.append(1)
                conn.sendall(reply)

    threading.Thread(target=serve, daemon=True).start()
    yield f"http://127.0.0.1:{srv.getsockname()[1]}/x", plan, hits
    srv.close()


def session() -> WreqSession:
    return WreqSession(max_retries=2, backoff_factor=0)


def test_every_attempt_cut_spends_the_budget(server):
    url, _, hits = server
    with pytest.raises(MaxRetriesError) as raised:
        session().get(url)
    assert len(hits) == 3
    assert isinstance(raised.value.__cause__, (wreq.BodyError, wreq.DecodingError, wreq.RequestError))


def test_cut_first_attempt_retries_to_the_whole_body(server):
    url, plan, hits = server
    plan[:] = [CUT, WHOLE]
    assert session().get(url).json() == {"a": 1}
    assert len(hits) == 2


def test_stream_keeps_the_body_lazy_and_does_not_retry(server):
    url, _, hits = server
    response = session().get(url, stream=True)
    with pytest.raises((wreq.BodyError, wreq.DecodingError, wreq.RequestError)):
        response.json()
    assert len(hits) == 1


def test_an_error_status_with_a_cut_body_keeps_its_status(server):
    url, plan, hits = server
    plan[:] = [CUT_403]
    assert session().post(url).status_code == 403
    assert len(hits) == 1


def test_a_size_probe_reads_no_body_of_a_200(server):
    url, plan, hits = server
    plan[:] = [NO_HEAD]
    assert probe_size(Segment(url, None, None, 0.0), session()) is None
    assert len(hits) == 2


def test_a_ranged_read_reads_no_body_of_a_200(server):
    url, _, hits = server
    assert ranged_get(url, session(), "bytes=0-9") is None
    assert len(hits) == 1
