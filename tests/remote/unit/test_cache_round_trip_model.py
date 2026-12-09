"""Every case of a small model of the remote session cache round trip, run on the real server functions.

Two cache keys, each absent or holding one of two texts at the client, and each kept, deleted or rewritten with
either text by the session: 144 cases for each upload form.
"""

import base64
import itertools
import zlib

import pytest

from unshackle.core.api import handlers
from unshackle.core.config import config

pytestmark = pytest.mark.unit

KEYS = ("a", "dir/b")
TEXTS = ('{"v": 1}', '{"v": 2}')
CLIENT = list(itertools.product((None, *TEXTS), repeat=len(KEYS)))
SESSION = list(itertools.product(("keep", "delete", *TEXTS), repeat=len(KEYS)))


def upload(client: dict[str, str], text: bool) -> dict[str, str]:
    """The cache map a client sends, in the plain text form or the base64 zlib form."""
    if text:
        return dict(client)
    return {key: base64.b64encode(zlib.compress(value.encode())).decode() for key, value in client.items()}


def on_disk(root) -> dict[str, str]:
    return {p.relative_to(root).as_posix()[: -len(".json")]: p.read_text() for p in root.rglob("*.json")}


@pytest.mark.parametrize("text", [False, True], ids=["cache", "cache_text"])
def test_the_close_reply_holds_exactly_the_files_the_session_changed(tmp_path, monkeypatch, text: bool) -> None:
    monkeypatch.setattr(config.directories, "cache", tmp_path)
    for n, (held, actions) in enumerate(itertools.product(CLIENT, SESSION)):
        tag = f"s{n}"
        client = {key: value for key, value in zip(KEYS, held, strict=True) if value is not None}
        if client:
            handlers.write_client_cache(upload(client, text), tag, text)
        root = tmp_path / tag
        root.mkdir(exist_ok=True)
        assert on_disk(root) == client, (held, actions)

        for key, action in zip(KEYS, actions, strict=True):
            path = root / f"{key}.json"
            if action == "delete":
                path.unlink(missing_ok=True)
            elif action != "keep":
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(action)

        returned = {
            key: zlib.decompress(base64.b64decode(value)).decode()
            for key, value in handlers.collect_cache_files(tag).items()
        }
        changed = {key: value for key, value in on_disk(root).items() if client.get(key) != value}
        assert returned == changed, (held, actions)
