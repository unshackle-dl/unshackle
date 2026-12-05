from __future__ import annotations

import importlib.util
import inspect
from pathlib import Path

import click
import pytest

from tests.admission import refusal
from unshackle.commands.dl import dl
from unshackle.core.dl_options import (
    DEFAULT_DOWNLOAD_PARAMS,
    DL_OPTION_ALIASES,
    DL_OPTIONS,
    FORWARDED_DL_PARAMS,
    cast_dl_params,
)
from unshackle.core.run_plan import session_request
from unshackle.core.tracks import Audio, Subtitle, Video

CLI_ONLY = {DL_OPTION_ALIASES.get(name, name) for name, option in DL_OPTIONS.items() if option is None}


def test_the_table_decides_every_dl_option():
    """A new dl option fails here until DL_OPTIONS says whether the REST API takes it."""
    cli_names = {p.name for p in dl.cli.params}
    assert {DL_OPTION_ALIASES.get(name, name) for name in DL_OPTIONS} == cli_names
    assert set(cast_dl_params(dl.cli, {})) == cli_names - CLI_ONLY


ROOT = Path(__file__).parents[3]
HOOK_SPEC = importlib.util.spec_from_file_location("download_fields", ROOT / "docs/hooks/download_fields.py")
assert HOOK_SPEC and HOOK_SPEC.loader
download_fields = importlib.util.module_from_spec(HOOK_SPEC)
HOOK_SPEC.loader.exec_module(download_fields)


def test_the_openapi_yaml_documents_each_api_dl_option_with_its_default():
    """The download request body documents every dl option the API takes, with its API default, beside its own
    request keys. A missing default reads as null."""
    properties = download_fields.request_schema()["properties"]
    assert DEFAULT_DOWNLOAD_PARAMS.keys() <= properties.keys()
    assert properties.keys() - DEFAULT_DOWNLOAD_PARAMS.keys() == {"service", "title_id", "remote", "client_name", "cdm"}
    assert {key: properties[key].get("default") for key in DEFAULT_DOWNLOAD_PARAMS} == DEFAULT_DOWNLOAD_PARAMS


def test_the_docs_hook_renders_a_row_for_each_request_field():
    """mkdocs.yml loads the hook, which renders one row for each request body field."""
    assert "docs/hooks/download_fields.py" in (ROOT / "mkdocs.yml").read_text(encoding="utf-8")
    schema = download_fields.request_schema()
    rows = download_fields.render(schema).splitlines()[2:]
    assert [row.split("`")[1] for row in rows] == list(schema["properties"])


def test_api_defaults_cast_to_the_dl_defaults():
    """``wanted`` keeps its API default of no keys, which dl reads as every title, like the CLI's None."""
    ctx = click.Context(dl.cli)
    expected = {p.name: p.type_cast_value(ctx, p.get_default(ctx)) for p in dl.cli.params if p.name not in CLI_ONLY}
    assert cast_dl_params(dl.cli, {}) == {**expected, "wanted": []}


def test_cli_only_options_never_reach_dl():
    cast = cast_dl_params(dl.cli, {"postscript": ["rm -rf /"], "speed_limit": "1M", "list_": True})
    assert not CLI_ONLY & cast.keys()


@pytest.mark.parametrize(
    "value,expected",
    [
        ("HDR10+", [Video.Range.HDR10P]),
        (["dv", "HDR10+"], [Video.Range.DV, Video.Range.HDR10P]),
        ([], [Video.Range.SDR]),
        (None, [Video.Range.SDR]),
    ],
)
def test_range_takes_the_api_spellings(value, expected):
    assert cast_dl_params(dl.cli, {"range": value})["range_"] == expected


def test_values_are_cast_by_the_dl_click_types():
    cast = cast_dl_params(
        dl.cli,
        {
            "quality": "1080p,720",
            "vcodec": "H265",
            "acodec": ["EC3"],
            "range": ["HDR10+", "dv"],
            "lang": ["en"],
            "slow": "20-40",
            "wanted": ["S01E01"],
            "downloads": 3,
            "sub_format": "srt",
            "output_dir": "",
            "cdm_only": False,
            "sample": "0-60",
            "tvdb_order": "dvd",
        },
    )
    assert cast["quality"] == [1080, 720]
    assert cast["vcodec"] == [Video.Codec.HEVC]
    assert cast["acodec"] == [Audio.Codec.EC3]
    assert cast["range_"] == [Video.Range.HDR10P, Video.Range.DV]
    assert cast["lang"] == ["en"]
    assert (cast["slow"], cast["wanted"]) == ((20, 40), ["1x1"])
    assert (cast["downloads"], cast["sample"], cast["tvdb_order"]) == (3, (0, 60), "dvd")
    assert cast["sub_format"] is Subtitle.Codec.SubRip
    assert (cast["output_dir"], cast["cdm_only"], cast["s_lang"]) == (None, False, ["all"])


def test_every_dl_option_reaches_dl_result():
    """An option outside the dl.__init__ and dl.result signatures is read from ctx.params elsewhere."""
    named = set(inspect.signature(dl.__init__).parameters) | set(inspect.signature(dl.result).parameters)
    assert {p.name for p in dl.cli.params} - named == {
        "server",
        "remote",
        "local_proxy",
        "reset_cache",
        "no_cache",
        "cdm_name",
        "import_file",
    }


@pytest.mark.parametrize(
    "parent_params,sent",
    [
        (
            {"lang": ["orig"], "v_lang": None, "a_lang": [], "s_lang": ["all"], "acodec": None, "forced_subs": 0},
            {"lang": ["orig"], "a_lang": [], "s_lang": ["all"], "forced_subs": False},
        ),
        ({"exact_lang": None, "quality": [1080]}, {"exact_lang": False}),
    ],
)
def test_the_client_sends_what_it_has_a_value_for(parent_params, sent):
    assert session_request(parent_params, {})["dl_params"] == sent


def test_no_forwarded_option_has_an_alias():
    """session_request reads the API name from the click context, so an aliased option cannot be forwarded."""
    assert not {name for name, _ in FORWARDED_DL_PARAMS} & DL_OPTION_ALIASES.keys()


@pytest.mark.parametrize("key", ["lang", "v_lang", "a_lang", "s_lang", "forced_s_lang"])
@pytest.mark.parametrize("value", ["en", "en,fr", [1], {"x": "en"}])
def test_api_rejects_a_non_array_language_value(key, value):
    """A string would reach dl.result and split into one-character language codes."""
    assert refusal({key: value}) == f"{key} must be an array of language strings"


@pytest.mark.parametrize(
    "data,error",
    [
        ({"tvdb_order": "nope"}, "Invalid tvdb_order"),
        ({"tag": ["a", "b"]}, "Invalid tag: expected a single value"),
        ({"proxy": {"host": "x"}}, "Invalid proxy: expected a single value"),
    ],
)
def test_api_refuses_a_value_the_dl_option_cannot_take(data, error):
    assert (refusal(data) or "").startswith(error)


def test_no_dl_option_needs_a_parse_step_the_cast_skips():
    """type_cast_value runs no callback, required check or envvar lookup, so none may appear on a dl option."""
    assert not [p.name for p in dl.cli.params if p.callback or p.required or getattr(p, "envvar", None)]


def test_null_takes_the_api_default():
    assert cast_dl_params(dl.cli, {key: None for key in DEFAULT_DOWNLOAD_PARAMS}) == cast_dl_params(dl.cli, {})


@pytest.mark.parametrize("key", ["downloads", "workers", "channels", "latest_episodes", "max_downloads"])
def test_a_boolean_is_not_a_number(key):
    with pytest.raises(click.BadParameter, match=f"Invalid {key}: expected a number"):
        cast_dl_params(dl.cli, {key: True})


def test_max_downloads_must_be_a_positive_integer():
    assert refusal({"max_downloads": 0}) == "max_downloads must be a positive integer"


@pytest.mark.parametrize("value", [[1], [None], {"a": 1}])
def test_a_non_string_range_is_a_validation_error(value):
    assert (refusal({"range": value}) or "").startswith("Invalid range")


def test_the_worker_keeps_the_code_of_an_api_error(tmp_path, monkeypatch):
    import json

    from unshackle.core.api import download_worker
    from unshackle.core.api.errors import APIError
    from unshackle.core.remote_protocol import APIErrorCode

    def refuse(*args, **kwargs):
        raise APIError(APIErrorCode.INVALID_PARAMETERS, "Invalid workers: expected a number, not a boolean")

    monkeypatch.setattr(download_worker, "perform_download", refuse)
    monkeypatch.setattr(download_worker, "relay_prompts", lambda callback: None)
    payload, result = tmp_path / "payload.json", tmp_path / "result.json"
    payload.write_text(json.dumps({"job_id": "j", "service": "EXAMPLE", "title_id": "t", "parameters": {}}))
    download_worker.main(["download_worker", str(payload), str(result)])
    assert json.loads(result.read_text())["error_code"] == "INVALID_PARAMETERS"
