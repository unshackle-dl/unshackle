from typing import Any

import pytest
import requests
from pyplayready.remote.remotecdm import RemoteCdm as PlayReadyRemoteCdm
from pywidevine.remotecdm import RemoteCdm as WidevineRemoteCdm

from unshackle.core.cdm.unprobed_remote_cdm import UnprobedPlayReadyRemoteCdm, UnprobedWidevineRemoteCdm

HOST = "http://cdm.invalid"


def widevine(**overrides: Any) -> Any:
    args = dict(
        device_type="ANDROID", system_id=4464, security_level=3000, host=HOST, secret="s3cret", device_name="dev"
    )
    return UnprobedWidevineRemoteCdm(**{**args, **overrides})


def playready(**overrides: Any) -> Any:
    args = dict(security_level=3000, host=HOST, secret="s3cret", device_name="dev")
    return UnprobedPlayReadyRemoteCdm(**{**args, **overrides})


class FakeResponse:
    status_code = 200

    def json(self) -> dict:
        device = {"system_id": 4464, "security_level": 3000}
        return {"status": 200, "data": {"device": device, "session_id": "00ff"}}


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    """Record every GET, so a test sees what the upstream methods send through the session."""
    calls: list[tuple[str, Any]] = []

    def get(self: requests.Session, url: str, **kwargs: Any) -> FakeResponse:
        calls.append((url, self.headers.get("X-Secret-Key")))
        return FakeResponse()

    monkeypatch.setattr(requests.Session, "get", get)
    monkeypatch.setattr(requests, "head", lambda *a, **k: pytest.fail("the Server header probe ran"))
    return calls


@pytest.mark.parametrize("make, base", [(widevine, WidevineRemoteCdm), (playready, PlayReadyRemoteCdm)])
def test_open_goes_through_upstream_session_without_probe(make: Any, base: type, sent: list) -> None:
    cdm = make()
    assert isinstance(cdm, base)
    assert cdm.open() == b"\x00\xff"
    assert sent == [(f"{HOST}/dev/open", "s3cret")]


@pytest.mark.parametrize("make", [widevine, playready])
def test_host_with_a_trailing_slash_gives_a_single_slash_path(make: Any, sent: list) -> None:
    make(host=f"{HOST}/").open()
    assert sent == [(f"{HOST}/dev/open", "s3cret")]


@pytest.mark.parametrize("make", [widevine, playready])
@pytest.mark.parametrize("field", ["host", "secret", "device_name"])
def test_missing_connection_field_raises(make: Any, field: str) -> None:
    with pytest.raises(ValueError):
        make(**{field: ""})
