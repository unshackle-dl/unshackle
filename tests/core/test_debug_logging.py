"""Unit tests for the structured debug logger: JSONL output, secret redaction / key gating,
the log_event / timed_operation primitives, the convenience-helper message override (regression
for the hardcoded-message TypeError footgun), and tool_run logging."""

from __future__ import annotations

import datetime
import json
import threading
from pathlib import Path

import pytest

from tests.core.test_launch_context import cli_dl
from unshackle.core.config import config
from unshackle.core.utilities import (
    close_debug_logger,
    get_debug_logger,
    init_debug_logger,
    log_event,
    timed_operation,
)
from unshackle.core.utils.redact import (
    mask_content_keys,
    redact_path,
    redact_secrets,
    redact_text,
    redact_url,
    safe_display_url,
)
from unshackle.core.utils.subprocess import log_tool_run, tool_reason

pytestmark = pytest.mark.unit


def read_entries(path: Path) -> list[dict]:
    """Parse a JSONL debug log into a list of dicts (proves every line is valid JSON)."""
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def find(entries: list[dict], operation: str) -> dict:
    matches = [e for e in entries if e.get("operation") == operation]
    assert matches, f"no entry with operation={operation!r} (have {[e.get('operation') for e in entries]})"
    return matches[0]


@pytest.fixture
def debug_log(tmp_path: Path):
    """Enabled debug logger writing to a temp JSONL file; torn down after each test."""
    path = tmp_path / "debug.jsonl"
    init_debug_logger(log_path=path, enabled=True)
    yield path
    close_debug_logger()


@pytest.fixture
def debug_log_with_keys(tmp_path: Path):
    """Enabled debug logger with log_keys=True (mirrors config.debug_keys)."""
    path = tmp_path / "debug_keys.jsonl"
    init_debug_logger(log_path=path, enabled=True, log_keys=True)
    yield path
    close_debug_logger()


def test_every_line_is_valid_json_with_required_fields(debug_log: Path):
    log_event("sample_event", message="hi", context={"a": 1})
    close_debug_logger()  # flush session_end
    entries = read_entries(debug_log)
    assert entries, "expected at least one JSONL entry"
    for e in entries:
        assert {"timestamp", "session_id", "level", "operation"} <= e.keys()
    assert {"session_start", "session_end"} <= {e["operation"] for e in entries}


def test_session_id_is_stable_across_entries(debug_log: Path):
    log_event("a")
    log_event("b")
    close_debug_logger()
    ids = {e["session_id"] for e in read_entries(debug_log)}
    assert len(ids) == 1


def test_log_event_emits_with_level_message_and_context(debug_log: Path):
    log_event("feature_done", level="INFO", message="did it", context={"count": 3})
    e = find(read_entries(debug_log), "feature_done")
    assert e["level"] == "INFO"
    assert e["message"] == "did it"
    assert e["context"] == {"count": 3}


def test_an_entry_masks_secret_values_and_local_paths(debug_log: Path):
    values = {"url": "https://h/x?access_token=T1", "password": "P1", "key": "K1", "file": f"{Path.home()}/a.txt"}
    log_event("masked_event", message="token=T1", context=values)

    masked = find(read_entries(debug_log), "masked_event")
    assert masked["message"] == "token=***"
    assert masked["context"] == {"url": "redacted", "password": "[REDACTED]", "key": "[REDACTED]", "file": "~/a.txt"}


def test_a_value_too_deep_for_the_log_never_raises(debug_log: Path):
    deep: list = []
    for _ in range(5000):
        deep = [deep]
    log_event("deep_event", context={"body": deep})
    log_event("after_event")

    assert find(read_entries(debug_log), "after_event")


def test_a_body_after_close_writes_no_file(debug_log: Path):
    logger = get_debug_logger()
    assert logger.write_body(logger.body_number(), ["GET", "h", "a"], ".txt", b"first") == "0001_GET_h_a.txt"
    close_debug_logger()

    assert logger.write_body(logger.body_number(), ["GET", "h", "b"], ".txt", b"late") is None
    assert [p.name for p in debug_log.with_suffix("").iterdir()] == ["0001_GET_h_a.txt"]


def test_a_body_file_of_an_earlier_run_is_never_overwritten(debug_log: Path):
    folder = debug_log.with_suffix("")
    folder.mkdir()
    (folder / "0001_GET_h_a.txt").write_bytes(b"earlier")
    logger = get_debug_logger()

    assert logger.write_body(logger.body_number(), ["GET", "h", "a"], ".txt", b"later") is None
    assert (folder / "0001_GET_h_a.txt").read_bytes() == b"earlier"


def start_dl_runs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, template: str) -> Path:
    """Start two ``dl`` runs of EXAMPLE in one second, each with one body file, and return their logs folder."""

    class FrozenClock(datetime.datetime):
        @classmethod
        def now(cls, tz: datetime.tzinfo | None = None) -> FrozenClock:
            return cls(2026, 1, 1, tzinfo=tz)

    logs = tmp_path / "logs"
    monkeypatch.setattr(datetime, "datetime", FrozenClock)
    monkeypatch.setattr(config, "debug", True)
    monkeypatch.setattr(config.directories, "logs", logs)
    monkeypatch.setattr(config.filenames, "debug_log", template)
    for _ in range(2):
        try:
            cli_dl(monkeypatch, tmp_path)
            logger = get_debug_logger()
            logger.write_body(logger.body_number(), ["GET", "h", "a"], ".txt", logger.session_id.encode())
        finally:
            close_debug_logger()
    return logs


@pytest.mark.usefixtures("example_service")
def test_two_dl_runs_in_one_second_write_two_logs_and_two_body_folders(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    logs = start_dl_runs(monkeypatch, tmp_path, "debug_{service}_{time}.jsonl")

    names = ["debug_EXAMPLE_20260101-000000", "debug_EXAMPLE_20260101-000000-2"]
    assert sorted(p.name for p in logs.iterdir()) == sorted([*names, *(f"{name}.jsonl" for name in names)])
    sessions = [{e["session_id"] for e in read_entries(logs / f"{name}.jsonl")} for name in names]
    assert [len(ids) for ids in sessions] == [1, 1]
    assert [{(logs / name / "0001_GET_h_a.txt").read_text()} for name in names] == sessions


@pytest.mark.usefixtures("example_service")
@pytest.mark.parametrize(
    ("template", "name"),
    [
        ("debug_{service}.jsonl", "debug_EXAMPLE.jsonl"),
        ("debug_{service}_{time:.8}.jsonl", "debug_EXAMPLE_20260101.jsonl"),
    ],
    ids=["no time", "date only"],
)
def test_dl_runs_append_to_the_one_log_of_a_template_without_the_full_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, template: str, name: str
) -> None:
    logs = start_dl_runs(monkeypatch, tmp_path, template)

    assert [p.name for p in logs.glob("*.jsonl")] == [name]
    assert len({e["session_id"] for e in read_entries(logs / name)}) == 2


def test_body_numbers_stay_unique_across_threads(debug_log: Path):
    logger = get_debug_logger()
    numbers: list[int] = []
    threads = [
        threading.Thread(target=lambda: numbers.extend(logger.body_number() for _ in range(200))) for _ in range(8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(numbers) == list(range(1, 1601))


def test_timed_operation_logs_success_and_duration(debug_log: Path):
    with timed_operation("work", level="INFO", context={"k": "v"}):
        pass
    e = find(read_entries(debug_log), "work")
    assert e["level"] == "INFO"
    assert e["success"] is True
    assert isinstance(e["duration_ms"], (int, float))
    assert e["context"] == {"k": "v"}


def test_timed_operation_logs_error_and_reraises(debug_log: Path):
    with pytest.raises(ValueError, match="boom"):
        with timed_operation("work_fail"):
            raise ValueError("boom")
    e = find(read_entries(debug_log), "work_fail")
    assert e["level"] == "ERROR"
    assert e["success"] is False
    assert "duration_ms" in e
    assert e["error"]["type"] == "ValueError"


def test_sanitize_redacts_sensitive_key_names(debug_log: Path):
    dl = get_debug_logger()
    cleaned = dl.sanitize_data(
        {
            "password": "hunter2",
            "token": "abc",
            "auth": "bearer x",
            "cookie": "sess=1",
            "secret": "s",
            "has_password": True,  # has_ prefix stays
            "quality": "1080p",  # non-secret stays
        }
    )
    assert cleaned["password"] == "[REDACTED]"
    assert cleaned["token"] == "[REDACTED]"
    assert cleaned["auth"] == "[REDACTED]"
    assert cleaned["cookie"] == "[REDACTED]"
    assert cleaned["secret"] == "[REDACTED]"
    assert cleaned["has_password"] is True
    assert cleaned["quality"] == "1080p"


def test_sanitize_gates_key_fields_unless_log_keys(debug_log: Path):
    dl = get_debug_logger()  # log_keys=False
    cleaned = dl.sanitize_data({"content_key": "deadbeef", "kid": "00112233", "key_found": True, "key_count": 2})
    assert cleaned["content_key"] == "[REDACTED]"  # redacted when log_keys False
    assert cleaned["kid"] == "00112233"  # kid whitelisted
    assert cleaned["key_found"] is True  # key_found whitelisted
    assert cleaned["key_count"] == 2  # _count whitelisted


def test_sanitize_keeps_keys_when_log_keys_enabled(debug_log_with_keys: Path):
    dl = get_debug_logger()  # log_keys=True
    cleaned = dl.sanitize_data({"content_key": "deadbeef"})
    assert cleaned["content_key"] == "deadbeef"


def test_sanitize_masks_query_param_secrets_in_nonurl_string(debug_log: Path):
    dl = get_debug_logger()
    cleaned = dl.sanitize_data({"blob": "creds token=abc password=hunter2"})
    assert "token=***" in cleaned["blob"]
    assert "password=***" in cleaned["blob"]
    assert "hunter2" not in cleaned["blob"]


def test_sanitize_collapses_urls(debug_log: Path):
    dl = get_debug_logger()
    cleaned = dl.sanitize_data(
        {
            "segment": "https://cdn.example.net/a/b/x_audio_144.mp4?token=abc",
            "manifest": "https://cdn.example.net/v/manifest.mpd",
            "proxy": "http://bob:secret@proxy.example:8080/x",
        }
    )
    assert cleaned["segment"] == "redacted.mp4"  # extension kept, host/path/query gone
    assert cleaned["manifest"] == "redacted.mpd"
    assert cleaned["proxy"] == "redacted"  # userinfo + host never reaches disk


def test_logged_content_url_is_collapsed_on_disk(debug_log: Path):
    log_event(
        "downloader_start",
        context={"first_url": "https://user:pw@cdn.example.net/seg_144.mp4?api_key=zzz"},
    )
    close_debug_logger()
    raw = debug_log.read_text(encoding="utf-8")
    assert "cdn.example.net" not in raw
    assert "user:pw" not in raw
    assert "api_key=zzz" not in raw
    assert "redacted.mp4" in raw


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("https://u:p@h/x", "https://***@h/x"),
        ("https://h/x?token=abc&q=1", "https://h/x?token=***&q=1"),
        ("https://h/x?password=p", "https://h/x?password=***"),
        ("nothing secret here", "nothing secret here"),
    ],
)
def test_redact_text(text: str, expected: str):
    assert redact_text(text) == expected


def test_redact_text_masks_known_secrets_longest_first():
    out = redact_text("a=foobar b=foo", secrets=["foo", "foobar"])
    assert "foobar" not in out
    assert out == "a=*** b=***"


KID = "fedcba9876543210fedcba9876543210"
KEY = "0123456789abcdef0123456789abcdef"


@pytest.mark.parametrize("key", [KEY, KEY.upper()], ids=["lower", "upper"])
@pytest.mark.parametrize(
    "text",
    [
        "mp4decrypt --key {kid}:{key} --key 12:{key} in.mp4 out.mp4",
        "['mp4decrypt', '--key', '{kid}:{key}', '--key', '1:{key}', 'in.mp4']",
        "packager --keys label=0:key_id={kid}:key={key},label=1:key_id={kid}:key={key} --temp_dir /tmp",
        "Failed to parse --keys label=0:key_id={kid}:key={key}",
        "{kid}:{key} from cache",
    ],
    ids=["mp4decrypt", "list", "shaka", "shaka-stderr", "pair"],
)
def test_mask_content_keys_masks_only_the_key(text: str, key: str):
    assert mask_content_keys(text.format(kid=KID, key=key)) == text.format(kid=KID, key="***")


def test_mask_content_keys_masks_a_key_that_a_log_limit_cut():
    assert mask_content_keys(f"mp4decrypt --key {KID}:{KEY[:20]}") == f"mp4decrypt --key {KID}:***"


def test_mask_content_keys_masks_what_tool_reason_leaves_of_the_shaka_keys():
    keys = ",".join(f"label={n}:key_id={KID}:key={KEY}" for n in range(3))
    reason = mask_content_keys(tool_reason(f"Failed to parse --keys {keys}"))
    assert KEY[-8:] not in reason and KEY[:8] not in reason
    assert reason.endswith(f",label=2:key_id={KID}:key=***")


@pytest.mark.parametrize("key", [f"{KEY}f", f"0x{KEY}", f"zz{KEY}", f"{KEY[:8]}-{KEY[8:]}"])
def test_mask_content_keys_masks_a_key_that_the_tool_refuses(key: str):
    text = "Empty key or invalid hex string for key: {key}; Failed to parse --keys label=0:key_id={kid}:key={key}"
    assert mask_content_keys(text.format(kid=KID, key=key)) == text.format(kid=KID, key="***")


@pytest.mark.parametrize(
    "text",
    [
        f"mp4decrypt failed on {KID}.mp4: exit code 1",
        f"packager input={KEY}.mp4,stream=0,output={KID}_decrypted.mp4",
        f"key_id={KID}",
        f"md5 12:{KEY}",
        f"cache key={KEY}",
        f"{KEY}{KEY}:{KEY}",
        f"{KID}:{KEY}{KEY}",
        f"{KID}:12",
    ],
)
def test_mask_content_keys_keeps_a_kid_a_hash_and_a_file_name(text: str):
    assert mask_content_keys(text) == text


def test_safe_display_url_strips_userinfo_and_query():
    assert safe_display_url("https://u:p@host:8080/a/b?token=x&y=2") == "https://host:8080/a/b"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://cdn.x/a/seg_144.mp4?t=1", "redacted.mp4"),
        ("https://cdn.x/v/manifest.mpd", "redacted.mpd"),
        ("https://cdn.x/v/playlist.m3u8", "redacted.m3u8"),
        ("http://u:p@cdn.x/seg.m4s", "redacted.m4s"),
        ("https://api.example/auth/token", "redacted"),  # no extension
    ],
)
def test_redact_url_collapses_to_redacted_ext(url: str, expected: str):
    assert redact_url(url) == expected


def test_redact_url_leaves_nonurl_untouched():
    assert redact_url("just some text, no url") == "just some text, no url"


def test_redact_url_handles_url_embedded_in_text():
    assert redact_url("got https://cdn.x/a.mp4 ok") == "got redacted.mp4 ok"


def test_redact_path_strips_install_root():
    # redact.py resolves the project/install root as the <unshackle> anchor.
    from unshackle.core.utils import redact as redact_mod

    root = str(Path(redact_mod.__file__).resolve().parents[3])
    assert redact_path(f"{root}/temp/Audio.mp4") == "<unshackle>/temp/Audio.mp4"


def test_redact_path_strips_home_dir():
    home = str(Path.home())
    assert redact_path(f"{home}/elsewhere/x").startswith("~/")


def test_redact_path_leaves_relative_paths_untouched():
    assert redact_path("temp/Audio.mp4") == "temp/Audio.mp4"


def test_redact_path_disabled_by_config(monkeypatch):
    # config.redact_paths: false shows full paths verbatim
    from unshackle.core.config import config
    from unshackle.core.utils import redact as redact_mod

    root = str(Path(redact_mod.__file__).resolve().parents[3])
    full = f"{root}/temp/Audio.mp4"
    monkeypatch.setattr(config, "redact_paths", False, raising=False)
    assert redact_path(full) == full
    monkeypatch.setattr(config, "redact_paths", True, raising=False)
    assert redact_path(full) == "<unshackle>/temp/Audio.mp4"


def test_redact_secrets_keeps_the_url_but_drops_credentials_and_paths():
    root = str(Path(__import__("unshackle.core.utils.redact", fromlist=["x"]).__file__).resolve().parents[3])
    out = redact_secrets(f"404 Not Found: https://u:p@cdn.x/a/b.mpd?token=t (cwd {root}/temp)")
    assert "cdn.x/a/b.mpd" in out
    assert "u:p@" not in out
    assert "token=t" not in out
    assert "<unshackle>/temp" in out


def test_logged_output_dir_is_path_redacted(debug_log: Path):
    root = str(Path(__import__("unshackle.core.utils.redact", fromlist=["x"]).__file__).resolve().parents[3])
    log_event("downloader_start", context={"output_dir": f"{root}/temp", "filename": "Audio_3eeab4ed.mp4"})
    e = find(read_entries(debug_log), "downloader_start")
    assert e["context"]["output_dir"] == "<unshackle>/temp"
    assert e["context"]["filename"] == "Audio_3eeab4ed.mp4"  # bare filename untouched


def test_log_drm_operation_accepts_message_and_level_override(debug_log: Path):
    dl = get_debug_logger()
    # Previously raised: TypeError: log() got multiple values for keyword argument 'message'
    dl.log_drm_operation("Widevine", "license_request", level="INFO", message="custom msg", kid="abc")
    e = find(read_entries(debug_log), "drm_license_request")
    assert e["message"] == "custom msg"
    assert e["level"] == "INFO"
    assert e["drm_type"] == "Widevine"


def test_log_vault_query_accepts_message_override(debug_log: Path):
    get_debug_logger().log_vault_query("local", "get_key", message="hit", key_found=True)
    e = find(read_entries(debug_log), "vault_get_key")
    assert e["message"] == "hit"
    assert e["vault"] == "local"


def test_log_service_call_accepts_message_override(debug_log: Path):
    get_debug_logger().log_service_call("POST", "https://api.example/x", message="license", status=200)
    e = find(read_entries(debug_log), "service_call")
    assert e["message"] == "license"
    assert e["request"]["method"] == "POST"
    assert e["request"]["status"] == 200


def test_log_tool_run_success_is_debug(debug_log: Path):
    log_tool_run("ffmpeg concat", "ffmpeg", 0, duration_ms=12.3, segments=5)
    e = find(read_entries(debug_log), "tool_run")
    assert e["level"] == "DEBUG"
    assert e["context"]["tool"] == "ffmpeg"
    assert e["context"]["returncode"] == 0
    assert e["context"]["segments"] == 5


def test_log_tool_run_failure_is_error(debug_log: Path):
    log_tool_run("mkvpropedit tags", "mkvpropedit", 2)
    e = find(read_entries(debug_log), "tool_run")
    assert e["level"] == "ERROR"
    assert "failed" in e["message"]
