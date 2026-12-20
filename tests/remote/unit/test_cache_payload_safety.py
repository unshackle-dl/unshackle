import base64
import datetime as dt
import json
import logging
import zlib
from types import SimpleNamespace

import pytest

from unshackle.core.api import handlers
from unshackle.core.api.sanitize import safe_cache_payload
from unshackle.core.cacher import Cacher
from unshackle.core.config import config
from unshackle.core.remote_service import RemoteService

pytestmark = pytest.mark.unit

TAG = "TESTSVC"


def b64z(text: str) -> str:
    return base64.b64encode(zlib.compress(text.encode())).decode("ascii")


@pytest.mark.parametrize("text", ['{"a": [1, "b", null]}', '"token"'])
def test_plain_json_is_safe(text) -> None:
    assert safe_cache_payload(text)


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        '{"py/object": "collections.OrderedDict"}',
        '{"py/type": "builtins.dict"}',
        '{"py/function": "builtins.print"}',
        '{"py/repr": "builtins/1"}',
        '{"py/reduce": [{"py/function": "builtins.print"}, {"py/tuple": ["x"]}]}',
        '{"py/object": "datetime.datetime", "__reduce__": [{"py/type": "collections.OrderedDict"}, []]}',
        '{"py/object": "datetime.datetime", "py/state": {}}',
        pytest.param("[" * 100000 + "]" * 100000, id="deep-nesting"),
        pytest.param("[" * 200 + "]" * 200, id="over-depth-limit"),
    ],
)
def test_unsafe_payload_is_refused(text) -> None:
    assert safe_cache_payload(text) is False


def save_returned(cache_map: dict) -> None:
    RemoteService.save_returned_cache(SimpleNamespace(service_tag=TAG, log=logging.getLogger("test")), cache_map)


@pytest.mark.parametrize(
    "write", [lambda m: handlers.write_client_cache(m, TAG), save_returned], ids=["server", "client"]
)
def test_writer_skips_unsafe_entry(tmp_path, monkeypatch, write) -> None:
    monkeypatch.setattr(config.directories, "cache", tmp_path)
    write({"good": b64z('{"a": 1}'), "bad": b64z('{"py/function": "builtins.print"}')})
    assert (tmp_path / TAG / "good.json").exists()
    assert not (tmp_path / TAG / "bad.json").exists()


@pytest.mark.parametrize(
    "expiration",
    [None, dt.datetime(2030, 1, 1, 12, 0, 0), dt.datetime(2030, 1, 1, 12, 0, 0, tzinfo=dt.UTC)],
    ids=["none", "naive", "aware"],
)
def test_real_cacher_file_round_trips(tmp_path, monkeypatch, expiration) -> None:
    monkeypatch.setattr(config.directories, "cache", tmp_path / "src")
    cache = Cacher(TAG, "tok")
    cache.set({"token": "abc", "n": [1, 2]}, expiration=expiration)
    text = cache.path.read_text(encoding="utf8")

    monkeypatch.setattr(config.directories, "cache", tmp_path / "dst")
    save_returned({"tok": b64z(text)})
    assert Cacher(TAG).get("tok").data == {"token": "abc", "n": [1, 2]}


def test_text_cache_keeps_the_payload_check_and_the_budget(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(config.directories, "cache", tmp_path)
    handlers.write_client_cache({"good": '{"a": 1}', "bad": '{"py/function": "builtins.print"}'}, TAG, text=True)
    assert (tmp_path / TAG / "good.json").read_text(encoding="utf-8") == '{"a": 1}'
    assert not (tmp_path / TAG / "bad.json").exists()
    too_many = {f"k{i}": "{}" for i in range(handlers.MAX_SESSION_CACHE_KEYS + 1)}
    with pytest.raises(handlers.APIError, match="cache_text must hold at most"):
        handlers.write_client_cache(too_many, "many", text=True)

    monkeypatch.setattr(handlers, "MAX_SESSION_CACHE_BYTES", 16)
    big = '"' + "a" * 15 + '"'
    for form, value in (("text", big), ("b64", b64z(big))):
        with pytest.raises(handlers.APIError, match="more than"):
            handlers.write_client_cache({"big": value}, form, text=form == "text")
        assert not (tmp_path / form).exists()


def test_a_large_request_body_goes_brotli_compressed() -> None:
    import json

    import brotli

    from unshackle.core.remote_service import COMPRESS_MIN_BYTES, RemoteClient

    data = {"cache_text": {"a": "x" * COMPRESS_MIN_BYTES}}
    payload = RemoteClient.json_payload(data)
    assert payload["headers"]["Content-Encoding"] == "br"
    assert json.loads(brotli.decompress(payload["data"])) == data
    assert RemoteClient.json_payload({"a": 1}) == {"json": {"a": 1}}


def test_a_body_json_cannot_encode_goes_unchanged_to_requests() -> None:
    from unshackle.core.remote_service import RemoteClient

    data = {"argv": "caf\udce9", "x": float("nan")}
    assert RemoteClient.json_payload(data) == {"json": data}


def test_the_client_withholds_a_cache_file_the_server_refuses(tmp_path, monkeypatch, caplog) -> None:
    cache_dir = tmp_path / TAG
    cache_dir.mkdir()
    (cache_dir / "plain.json").write_text('{"token": "a"}', encoding="utf-8")
    (cache_dir / "typed.json").write_text('{"py/object": "collections.OrderedDict"}', encoding="utf-8")
    (cache_dir / "binary.json").write_bytes(b'{"token": "\xff"}')
    monkeypatch.setattr(config.directories, "cache", tmp_path)
    stub = SimpleNamespace(service_tag=TAG, log=logging.getLogger("test"))

    with caplog.at_level(logging.DEBUG, logger="test"):
        assert RemoteService.load_cache_files(stub, None) == {"plain": '{"token": "a"}'}
    assert caplog.messages == ["Withheld 2 cache file(s) from the remote server"]


def collected(tmp_path, monkeypatch, sent: dict, change) -> dict:
    monkeypatch.setattr(config.directories, "cache", tmp_path)
    handlers.write_client_cache({key: b64z(text) for key, text in sent.items()}, TAG)
    change(tmp_path / TAG)
    return {
        key: zlib.decompress(base64.b64decode(blob)).decode() for key, blob in handlers.collect_cache_files(TAG).items()
    }


def test_session_close_returns_only_the_files_the_session_changed(tmp_path, monkeypatch) -> None:
    def change(cache_dir):
        (cache_dir / "session" / "b.json").write_text('{"token": "new"}', encoding="utf-8")
        (cache_dir / "c.json").write_text('{"made": 1}', encoding="utf-8")

    sent = {"a": '{"token": "same"}', "session/b": '{"token": "old"}'}
    assert collected(tmp_path, monkeypatch, sent, change) == {"session/b": '{"token": "new"}', "c": '{"made": 1}'}


def test_session_close_returns_nothing_for_an_unchanged_cache(tmp_path, monkeypatch) -> None:
    assert collected(tmp_path, monkeypatch, {"a": '{"x": 1}', "session/b": '{"y": 2}'}, lambda _: None) == {}


def test_a_cache_dir_with_no_client_digests_returns_every_file(tmp_path, monkeypatch) -> None:
    def change(cache_dir):
        (cache_dir / handlers.CLIENT_DIGESTS).unlink()

    assert collected(tmp_path, monkeypatch, {"a": '{"x": 1}'}, change) == {"a": '{"x": 1}'}


def test_the_cache_goes_as_text_up_to_the_cap_and_compressed_past_it(monkeypatch) -> None:
    from unshackle.core import remote_service

    files = {"a": json.dumps({"name": "\u00e9" * 600}, ensure_ascii=False)}
    monkeypatch.setattr(remote_service, "TEXT_CACHE_BYTES", len(json.dumps(files, ensure_ascii=False).encode()))
    assert remote_service.cache_login(files) == {"cache_text": files}

    monkeypatch.setattr(remote_service, "TEXT_CACHE_BYTES", remote_service.TEXT_CACHE_BYTES - 1)
    sent = remote_service.cache_login(files)["cache"]
    assert {k: zlib.decompress(base64.b64decode(v)).decode() for k, v in sent.items()} == files
