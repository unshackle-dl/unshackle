"""Session log forwarding: buffer semantics and mirror wrapping."""

import logging

import pytest

from unshackle.core.api.session_log import SessionLogBuffer, SessionLogMirror, capture_service_logs


def test_buffer_sequences_and_since() -> None:
    buf = SessionLogBuffer(maxlen=3)
    for i in range(5):
        buf.append(logging.INFO, f"msg {i}")
    records = buf.since(0)
    # bounded: only the newest 3 survive, sequence numbers keep counting
    assert [r["seq"] for r in records] == [3, 4, 5]
    assert buf.since(4) == [records[-1]]
    assert buf.last_seq == 5


def test_buffer_sanitizes_messages() -> None:
    buf = SessionLogBuffer()
    buf.append(logging.WARNING, "line1\nline2")
    record = buf.since(0)[0]
    assert "\n" not in record["message"]
    assert record["level"] == "WARNING"


def test_mirror_copies_all_levels_and_lazy_formatting() -> None:
    buf = SessionLogBuffer()
    mirror = SessionLogMirror(logging.getLogger("test-session-log"), buf)
    mirror.info("hello %s", "world")
    mirror.warning("warn")
    mirror.error("bad")
    messages = [(r["level"], r["message"]) for r in buf.since(0)]
    assert messages == [("INFO", "hello world"), ("WARNING", "warn"), ("ERROR", "bad")]


def test_mirror_buffers_below_logger_level() -> None:
    logger = logging.getLogger("test-session-log-level")
    logger.setLevel(logging.WARNING)
    buf = SessionLogBuffer()
    SessionLogMirror(logger, buf).info("still captured")
    assert [r["message"] for r in buf.since(0)] == ["still captured"]


def test_capture_service_logs_attaches_and_detaches() -> None:
    logger = logging.getLogger("test-capture-tag")
    buf = SessionLogBuffer()
    with capture_service_logs("test-capture-tag", buf):
        logger.warning("inside")
    logger.warning("outside")
    assert [r["message"] for r in buf.since(0)] == ["inside"]
    assert not logger.handlers


def test_capture_service_logs_none_buffer_noop() -> None:
    logger = logging.getLogger("test-capture-none")
    with capture_service_logs("test-capture-none", None):
        logger.warning("nothing captured")
    assert not logger.handlers


def test_capture_service_logs_lowers_level_for_window() -> None:
    logger = logging.getLogger("test-capture-level")
    logger.setLevel(logging.WARNING)
    buf = SessionLogBuffer()
    with capture_service_logs("test-capture-level", buf):
        assert logger.getEffectiveLevel() == logging.INFO
        logger.info("info inside window")
    assert logger.level == logging.WARNING
    assert [r["message"] for r in buf.since(0)] == ["info inside window"]


def test_transport_keys_block_profile_and_service_params() -> None:
    from unshackle.core.api.handlers import LIST_HANDLER_TRANSPORT_KEYS, SESSION_TRANSPORT_KEYS

    assert "profile" in SESSION_TRANSPORT_KEYS
    assert "service_params" in SESSION_TRANSPORT_KEYS
    assert "profile" in LIST_HANDLER_TRANSPORT_KEYS
    assert "service_params" in LIST_HANDLER_TRANSPORT_KEYS


def test_service_params_are_the_only_service_options_when_present() -> None:
    import click

    from unshackle.core.api.errors import APIError
    from unshackle.core.api.handlers import SESSION_TRANSPORT_KEYS, instantiate_service

    @click.command()
    @click.argument("title")
    @click.option("--profile", default=None)
    @click.option("--device", default=None)
    @click.option("--count", type=int, default=1)
    def cli(title: str, **kwargs: object) -> dict:
        return kwargs

    def build(data: dict) -> dict:
        return instantiate_service(click.Context(click.Command("dl")), module, "t", data, SESSION_TRANSPORT_KEYS)

    module = type("Svc", (), {"cli": cli})
    nested = {"profile": "work", "device": "tv", "service_params": {"profile": "QC", "count": "2"}}
    assert build(nested) == {"profile": "QC", "device": None, "count": 2}
    assert build({"profile": "work", "device": "tv"}) == {"profile": None, "device": "tv", "count": 1}
    with pytest.raises(APIError):
        build({"service_params": {"count": "x"}})


def test_service_params_keyed_by_flag_reach_an_option_with_another_name() -> None:
    import click

    from unshackle.core.api.handlers import SESSION_TRANSPORT_KEYS, instantiate_service

    @click.command()
    @click.argument("title")
    @click.option("--zone", "zone_code", default=None)
    @click.option("--lang", "svc_lang", default=None)
    def cli(title: str, **kwargs: object) -> dict:
        return kwargs

    module = type("Svc", (), {"cli": cli})
    data = {"service_params": {"zone": "eu", "svc_lang": "de", "lang": "fr"}}
    built = instantiate_service(click.Context(click.Command("dl")), module, "t", data, SESSION_TRANSPORT_KEYS)
    assert built == {"zone_code": "eu", "svc_lang": "de"}


def test_mirror_buffers_exception_cause() -> None:
    buf = SessionLogBuffer()
    mirror = SessionLogMirror(logging.getLogger("test-mirror-exc"), buf)
    try:
        raise ValueError("boom")
    except ValueError:
        mirror.exception("step failed")
    record = buf.since(0)[0]
    assert record["level"] == "ERROR"
    assert record["message"] == "step failed | ValueError: boom"
