import errno
from pathlib import Path
from types import SimpleNamespace

import pytest

from unshackle.core.cacher import Cacher
from unshackle.core.config import config
from unshackle.core.utils import ip_info

SERVER = {"ip": "1.1.1.1", "country": "gb"}


@pytest.fixture(autouse=True)
def cache_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(config.directories, "cache", tmp_path)
    return tmp_path


def patch_lookups(monkeypatch, proxied, server=SERVER, live_server=None, proxy_errors=0):
    """Answer the proxied lookup, the cached server lookup and the live server lookup."""
    live_server = live_server if live_server is not None else server

    def fake(session=None, cached=False, errors=None):
        if cached:
            return server
        if session is None:
            return live_server
        if errors is not None:
            errors.extend(OSError("refused") for _ in range(proxy_errors))
        return proxied

    monkeypatch.setattr(ip_info, "get_ip_info", fake)


def test_dead_proxy_raises(monkeypatch):
    patch_lookups(monkeypatch, None, proxy_errors=len(ip_info.build_providers()))
    with pytest.raises(ConnectionError, match=r"no IP lookup got through the proxy \(OSError\)"):
        ip_info.verify_proxy_exit(object())


def test_rate_limited_providers_do_not_reject(monkeypatch):
    patch_lookups(monkeypatch, None, proxy_errors=len(ip_info.build_providers()) - 1)
    assert ip_info.verify_proxy_exit(object()) == {}


def test_exit_ip_equal_to_server_raises(monkeypatch):
    patch_lookups(monkeypatch, {"ip": "1.1.1.1", "country": "gb"})
    with pytest.raises(ConnectionError, match="proxy exit IP is the IP of this machine"):
        ip_info.verify_proxy_exit(object())


def test_stale_cached_server_ip_does_not_reject(monkeypatch):
    patch_lookups(monkeypatch, {"ip": "1.1.1.1", "country": "gb"}, live_server={"ip": "3.3.3.3", "country": "gb"})
    assert ip_info.verify_proxy_exit(object())["country"] == "gb"


def test_distinct_exit_ip_passes(monkeypatch):
    patch_lookups(monkeypatch, {"ip": "2.2.2.2", "country": "us"})
    assert ip_info.verify_proxy_exit(object())["country"] == "us"


def test_unknown_server_ip_skips_comparison(monkeypatch):
    patch_lookups(monkeypatch, {"ip": "1.1.1.1", "country": "us"}, server=None)
    assert ip_info.verify_proxy_exit(object())["country"] == "us"


def test_proxied_lookup_ignores_env_proxy(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    sess = ip_info.lookup_session(SimpleNamespace(proxies={"all": "http://127.0.0.1:2"}))
    settings = sess.merge_environment_settings("https://ipinfo.io/json", {}, None, None, None)
    assert settings["proxies"]["https"] == "http://127.0.0.1:2"


def test_get_ip_info_collects_connection_errors_only(monkeypatch):
    def refused(session):
        raise OSError("refused")

    def no_usable_data(session):
        return None

    monkeypatch.setattr(ip_info, "build_providers", lambda: [("a", refused), ("b", no_usable_data)])
    errors: list[Exception] = []
    assert ip_info.get_ip_info(SimpleNamespace(proxies={"all": "http://127.0.0.1:9"}), errors=errors) is None
    assert [str(e) for e in errors] == ["refused"]


def test_require_skips_provider_missing_field(monkeypatch):
    lite = {"country": "ca", "timezone": ""}
    full = {"country": "ca", "timezone": "America/Edmonton"}
    monkeypatch.setattr(
        ip_info, "build_providers", lambda: [("lite", lambda s: dict(lite)), ("full", lambda s: dict(full))]
    )
    assert ip_info.get_ip_info(object())["_provider"] == "lite"
    assert ip_info.get_ip_info(object(), require=("timezone",))["timezone"] == "America/Edmonton"


def answer_by_proxy(monkeypatch):
    """The first provider is rate limited. The second gives one IP through a proxy and another without one."""

    def limited(session):
        raise ip_info.RateLimited

    def lookup(session):
        return {"ip": "2.2.2.2" if session.proxies else "1.1.1.1", "country": "gb", "country_code": "GB"}

    monkeypatch.setattr(ip_info, "build_providers", lambda: [("limited", limited), ("lookup", lookup)])


@pytest.mark.parametrize("key", [ip_info.CACHE_KEY, ip_info.PROVIDER_STATE_KEY])
def test_a_cut_cache_file_is_written_new(monkeypatch, caplog, key):
    answer_by_proxy(monkeypatch)
    entry = Cacher("global", key)
    entry.set({"ip": "9.9.9.9"}, expiration=3600)
    entry.path.write_bytes(entry.path.read_bytes()[:40])
    caplog.set_level("DEBUG")

    proxied = SimpleNamespace(proxies={"all": "http://proxy.example:1"})
    assert ip_info.verify_proxy_exit(proxied)["ip"] == "2.2.2.2"
    assert Cacher("global").get(key).data
    [record] = [record for record in caplog.records if "cannot be read" in record.getMessage()]
    assert record.levelname == "DEBUG"


def test_a_cache_folder_that_refuses_each_change_does_not_stop_the_lookup(monkeypatch, cache_dir, caplog):
    """The folder holds a superseded file to delete, and the lookup stores a new 429, an old 429 and the local IP."""
    answer_by_proxy(monkeypatch)
    Cacher("global", ip_info.PROVIDER_STATE_KEY).set({"lookup": {"rate_limited_at": 1}}, expiration=3600)
    superseded = cache_dir / "global" / "ip_info_v1.json"
    superseded.touch()

    def refuse(path, *args, **kwargs):
        raise PermissionError(errno.EACCES, "Permission denied", str(path))

    monkeypatch.setattr(Path, "write_text", refuse)
    monkeypatch.setattr(Path, "unlink", refuse)

    assert ip_info.get_ip_info(cached=True)["ip"] == "1.1.1.1"
    assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == [
        "Provider limited returned 429 (rate limited), trying next provider"
    ]
