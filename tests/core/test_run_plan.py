"""The run plan: one check of the dl options for the CLI and the REST download job, one cast for a served service."""

from __future__ import annotations

import logging
from typing import Any

import click
import pytest
from click.core import ParameterSource

from tests.drm_plugins import EXAMPLE, FLAGGED
from unshackle.commands.dl import apply_service_dl_overrides, dl
from unshackle.core import plugins, remote_service
from unshackle.core.api.errors import APIError, categorize_exception
from unshackle.core.config import config
from unshackle.core.dl_options import FORWARDED_DL_PARAMS
from unshackle.core.remote_protocol import APIErrorCode, coded
from unshackle.core.run_plan import (
    SESSION_DL_KEYS,
    PlanError,
    api_plan,
    bitrate_range,
    check_options,
    served_plan,
    session_request,
)
from unshackle.core.tracks import Audio, Video


def cli_params(*args: str) -> dict[str, Any]:
    """The dl params a CLI parse of ``args`` gives, with the service subcommand left out."""
    ctx = dl.cli.make_context("dl", [*args, "EXAMPLE"], resilient_parsing=True)
    return ctx.params


@pytest.mark.parametrize(
    ("args", "data", "message"),
    [
        (["--sample", "--include-sample"], {"sample": True, "include_sample": True}, "--sample and --include-sample"),
        (["--vbitrate", "5000", "--vbitrate-range", "1-2"], {"vbitrate": 5000, "vbitrate_range": "1-2"}, "--vbitrate"),
        (["--abitrate-range", "1-2-3"], {"abitrate_range": "1-2-3"}, "Invalid --abitrate-range"),
        (["-l", "all,-all"], {"lang": ["all", "-all"]}, "'all' cannot be excluded"),
        (["--require-audio", "-en"], {"require_audio": ["-en"]}, "--require-audio: en cannot be required"),
        (["-ado", "--no-audio"], {"audio_description_only": True, "no_audio": True}, "--audio-description-only"),
        (["--enrich"], {"enrich": True}, "--enrich requires"),
        (["-S", "--no-subs"], {"subs_only": True, "no_subs": True}, "--subs-only cannot be used with --no-subs"),
        (["-V", "-A"], {"video_only": True, "audio_only": True}, None),
        (["--tvdb-order", "official"], {"tvdb_order": "absolute", "tvdb_id": 1}, None),
        (
            ["--workers", "8", "--max-adaptive-workers", "4"],
            {"workers": 8, "max_adaptive_workers": 4},
            "4 is below the 8",
        ),
        (["--max-adaptive-workers", "1"], {"max_adaptive_workers": 1}, "--max-adaptive-workers 1 is below"),
        (["--workers", "8", "--max-adaptive-workers", "8"], {"workers": 8, "max_adaptive_workers": 8}, None),
    ],
)
def test_the_cli_and_the_api_refuse_the_same_run(args: list[str], data: dict, message: str | None) -> None:
    """Both front doors go through check_options, so a run dl refuses is a submit-time refusal over the API."""
    if message is None:
        check_options(cli_params(*args))
        return
    with pytest.raises(PlanError, match=message):
        check_options(cli_params(*args))
    with pytest.raises(PlanError, match=message):
        api_plan(data)


@pytest.mark.parametrize(
    ("args", "config_dl", "adaptive"),
    [
        ([], {}, True),
        (["--no-adaptive-workers"], {}, False),
        ([], {"adaptive_workers": False}, False),
        (["--adaptive-workers"], {"adaptive_workers": False}, True),
        (["--no-adaptive-workers"], {"adaptive_workers": True}, False),
    ],
)
def test_adaptive_workers_are_on_unless_the_command_line_or_the_config_turns_them_off(
    args: list[str], config_dl: dict[str, Any], adaptive: bool
) -> None:
    ctx = dl.cli.make_context("dl", [*args, "EXAMPLE"], default_map=config_dl, resilient_parsing=True)
    assert ctx.params["adaptive_workers"] is adaptive


@pytest.mark.parametrize(("args", "adaptive"), [([], False), (["--adaptive-workers"], True)])
def test_a_service_dl_block_turns_adaptive_workers_off_below_the_command_line(args: list[str], adaptive: bool) -> None:
    ctx = dl.cli.make_context("dl", [*args, "EXAMPLE"], resilient_parsing=True)
    apply_service_dl_overrides(ctx, {"adaptive_workers": False}, logging.getLogger("test"))
    assert ctx.params["adaptive_workers"] is adaptive


def test_select_titles_and_wanted_are_refused() -> None:
    with pytest.raises(PlanError, match="--select-titles"):
        check_options({"select_titles": True, "wanted": ["1x1"]})


def test_hybrid_needs_dovi_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    import unshackle.core.binaries as binaries

    monkeypatch.setattr(binaries, "DoviTool", None)
    with pytest.raises(PlanError, match="dovi_tool"):
        check_options({"range_": [Video.Range.HDR10], "generate_dv": True})
    check_options({"range_": [Video.Range.HDR10]})


def test_a_plan_error_is_an_invalid_parameters_api_error() -> None:
    error = categorize_exception(PlanError("--sample and --include-sample cannot be used together."))
    assert error.error_code is APIErrorCode.INVALID_PARAMETERS
    assert error.message == "--sample and --include-sample cannot be used together."


@pytest.mark.parametrize(("value", "expected"), [("6000-7000", (6000, 7000)), ("7000-6000", (6000, 7000)), ("", None)])
def test_bitrate_range_orders_its_ends(value: str, expected: Any) -> None:
    assert bitrate_range(value, "--vbitrate-range", "6000-7000") == expected


def test_the_api_plan_shapes_wanted_and_slow() -> None:
    plan = api_plan({"wanted": "S01E01, S01E02", "slow": [20, 40]})
    assert sorted(plan.params["wanted"]) == ["1x1", "1x2"]
    assert plan.params["slow"] == (20, 40)
    assert api_plan({"slow": True}).params["slow"] == (60, 120)
    with pytest.raises(PlanError, match="slow"):
        api_plan({"slow": [1, 2]})
    with pytest.raises(PlanError, match="wanted"):
        api_plan({"wanted": [1]})


def test_the_api_plan_records_where_each_value_came_from() -> None:
    plan = api_plan({"workers": 4, "quality": [1080], "cdm": "dev", "remote": "box"}, client_keys={"workers", "cdm"})
    assert plan.sources["workers"] is ParameterSource.COMMANDLINE
    assert plan.sources["cdm_name"] is ParameterSource.COMMANDLINE
    assert plan.sources["quality"] is ParameterSource.DEFAULT
    assert plan.sources["server"] is ParameterSource.DEFAULT
    assert (plan.params["cdm_name"], plan.params["remote"], plan.params["server"]) == ("dev", True, "box")
    ctx = plan.context(dl.cli, "EXAMPLE")
    assert ctx.invoked_subcommand == "EXAMPLE"
    assert ctx.get_parameter_source("workers") is ParameterSource.COMMANDLINE
    assert ctx.params == plan.params


@pytest.mark.usefixtures("example_service")
def test_dl_checks_the_plan_before_the_service_loads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "output_template", {"movies": "{title}"})
    with pytest.raises(PlanError, match="--sample and --include-sample"):
        dl.cli.main(["--sample", "--include-sample", "EXAMPLE", "t"], standalone_mode=False)


@pytest.mark.parametrize(
    "args",
    [
        (),
        (
            "--no-proxy",
            "-r",
            "DV,HDR10P",
            "-v",
            "HEVC",
            "-q",
            "1080,720",
            "--best-available",
            "-l",
            "orig,es-419",
            "--a-lang",
            "en",
            "--v-lang",
            "",
            "-a",
            "EC3",
            "--forced-subs",
            "--exact-lang",
        ),
    ],
)
@pytest.mark.parametrize("generate_dv", [False, True])
def test_the_served_plan_reads_what_session_request_sends(args: tuple[str, ...], generate_dv: bool) -> None:
    sent = {**cli_params(*args), "generate_dv": generate_dv}
    body = session_request(sent, {})
    plan = served_plan(body, "http://proxy", "work")
    forwarded = [*SESSION_DL_KEYS, *(key for key, _ in FORWARDED_DL_PARAMS), "no_proxy"]
    assert {k: plan.params[k] for k in forwarded} == {k: sent.get(k) for k in forwarded}
    assert (plan.params["proxy"], plan.params["profile"]) == ("http://proxy", "work")
    assert plan.sources["range_"] is ParameterSource.COMMANDLINE
    assert plan.sources["workers"] is ParameterSource.DEFAULT
    assert session_request(served_plan(body).params, {}) == body


def test_every_forwarded_option_round_trips_off_its_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """A new ``remote=`` kind fails here until session_request and served_plan both carry it."""
    monkeypatch.setattr(plugins, "PLUGINS", {"example": FLAGGED})
    off_default = {"langs": ["es-419", "ko"], "audio_codecs": [Audio.Codec.EC3], "flag": True, "value": "example"}
    sent = {**cli_params(), **{key: off_default[str(option.remote)] for key, option in FORWARDED_DL_PARAMS}}
    params = served_plan(session_request(sent, {})).params
    assert {key: params[key] for key, _ in FORWARDED_DL_PARAMS} == {key: sent[key] for key, _ in FORWARDED_DL_PARAMS}


def test_session_request_keeps_the_create_body_an_older_server_reads() -> None:
    params = cli_params("--no-proxy", "--profile", "work", "-r", "DV", "-v", "HEVC", "-q", "1080", "--best-available")
    body = session_request({**params, "generate_dv": True}, {"x": 1})
    assert list(body.items()) == [
        ("profile", "work"),
        ("no_proxy", True),
        ("range_", ["DV"]),
        ("vcodec", ["HEVC"]),
        ("quality", [1080]),
        ("best_available", True),
        ("generate_dv", True),
        (
            "dl_params",
            {
                "lang": ["orig"],
                "v_lang": [],
                "a_lang": [],
                "s_lang": ["all"],
                "acodec": [],
                "forced_subs": False,
                "exact_lang": False,
            },
        ),
        ("service_params", {"x": 1}),
    ]
    assert session_request({}, {}) == {"service_params": {}}


def test_a_service_option_travels_nested_and_never_overrides_a_dl_value() -> None:
    body = session_request({"profile": "work", "lang": ["en"]}, {"profile": "QC", "lang": 3})
    assert (body["profile"], body["dl_params"], "lang" in body) == ("work", {"lang": ["en"]}, False)
    assert body["service_params"] == {"profile": "QC", "lang": 3}


def test_the_served_plan_gives_an_old_client_the_dl_defaults() -> None:
    params = served_plan({}).params
    assert params["range_"] == [Video.Range.SDR]
    assert (params["vcodec"], params["quality"], params["acodec"]) == ([], [], [])
    assert (params["lang"], params["s_lang"]) == (["orig"], ["all"])
    assert (params["forced_subs"], params["exact_lang"], params["no_proxy"]) == (False, False, False)


def test_dl_params_set_only_the_options_a_remote_client_forwards() -> None:
    data = {"dl_params": {"proxy": "http://other", "no_cache": True, "range": ["DV"], "lang": ["en"]}}
    params = served_plan(data, "http://server").params
    assert (params["proxy"], params["no_cache"], params["range_"]) == ("http://server", False, [Video.Range.SDR])
    assert params["lang"] == ["en"]


def test_a_flat_key_counts_only_when_it_cannot_be_a_service_option() -> None:
    assert served_plan({"quality": "UHD"}).params["quality"] == []
    assert served_plan({"quality": [1080]}, flat={"quality"}).params["quality"] == [1080]
    assert served_plan({"quality": [1080], "service_params": {}}).params["quality"] == [1080]


@pytest.mark.parametrize(("value", "expected"), [("false", True), (1, True), (0, False), (None, False)])
def test_no_proxy_counts_by_truth_value_as_the_proxy_gate_reads_it(value: Any, expected: bool) -> None:
    assert served_plan({"no_proxy": value}).params["no_proxy"] is expected


@pytest.mark.parametrize(
    ("data", "key"),
    [
        ({"range_": ["SDR", "NOPE"]}, "range"),
        ({"vcodec": ["NOPE"]}, "vcodec"),
        ({"quality": ["best"]}, "quality"),
        ({"quality": [1080, 0]}, "quality"),
        ({"dl_params": {"acodec": ["NOPE"]}}, "acodec"),
        ({"dl_params": {"lang": [None, {"x": 1}]}}, "lang"),
        ({"dl_params": {"a_lang": [1]}}, "a_lang"),
    ],
)
def test_the_served_plan_refuses_an_unknown_value(data: dict[str, Any], key: str) -> None:
    with pytest.raises(PlanError, match=f"Invalid {key}"):
        served_plan({**data, "service_params": {}})


def test_a_plugin_drm_reaches_a_job_and_a_served_service_only_when_this_machine_loaded_the_plugin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {"example": FLAGGED})
    assert api_plan({"plugin_drm": "example"}).params["plugin_drm"] == "example"
    assert served_plan({"dl_params": {"plugin_drm": "example"}}).params["plugin_drm"] == "example"
    assert api_plan({}).params["plugin_drm"] is None

    monkeypatch.setattr(plugins, "PLUGINS", {"example": EXAMPLE})
    for plan in (lambda: api_plan({"plugin_drm": "example"}), lambda: served_plan({"dl_params": {"plugin_drm": [1]}})):
        with pytest.raises(PlanError, match="^No loaded DRM plugin with a dl flag has the id ") as e:
            plan()
        assert categorize_exception(e.value).error_code is APIErrorCode.INVALID_PARAMETERS


def relay_list(monkeypatch: pytest.MonkeyPatch, listed: Any) -> None:
    """No plugin on this machine, and a remote server ``box`` that answers ``listed`` (raised when it is an exception)."""

    def fetch(server: str | None, lean: bool = False) -> Any:
        if isinstance(listed, Exception):
            raise listed
        return listed

    monkeypatch.setattr(plugins, "PLUGINS", {})
    monkeypatch.setattr(config, "remote_services", {"box": {}})
    monkeypatch.setattr(remote_service, "remote_service_list", fetch)


LISTED = [{"tag": "EXAMPLE", "plugin_flags": {"word": "madeup"}}]
RELAYED = {"remote": "box", "service": "EXAMPLE", "plugin_drm": "madeup"}


def test_a_relayed_plugin_drm_passes_when_the_remote_server_lists_it_for_the_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    relay_list(monkeypatch, LISTED)
    assert api_plan(RELAYED).params["plugin_drm"] == "madeup"
    plan = served_plan({"dl_params": {"plugin_drm": "madeup"}}, relay=("box", "example"))
    assert plan.params["plugin_drm"] == "madeup"


@pytest.mark.parametrize(
    ("listed", "data"),
    [
        (LISTED, {**RELAYED, "plugin_drm": "typo"}),
        (LISTED, {**RELAYED, "service": "OTHER"}),
        (LISTED, {**RELAYED, "remote": None}),
        ([{"tag": "EXAMPLE", "plugin_flags": ["madeup"]}], RELAYED),
        ([{"tag": "EXAMPLE", "plugin_flags": {"word": 1}}], {**RELAYED, "plugin_drm": True}),
    ],
    ids=["unlisted_id", "other_service", "not_relayed", "flags_not_a_mapping", "id_not_text"],
)
def test_a_relayed_plugin_drm_that_the_remote_server_does_not_list_is_refused(
    monkeypatch: pytest.MonkeyPatch, listed: Any, data: dict[str, Any]
) -> None:
    relay_list(monkeypatch, listed)
    with pytest.raises(
        PlanError, match="^No DRM plugin with the id |^No loaded DRM plugin with a dl flag has the id "
    ) as e:
        api_plan(data)
    assert "\n" not in e.value.message
    assert categorize_exception(e.value).error_code is APIErrorCode.INVALID_PARAMETERS


@pytest.mark.parametrize(
    ("listed", "code"),
    [
        (None, APIErrorCode.SERVICE_UNAVAILABLE),
        (coded(click.ClickException("rejected"), APIErrorCode.AUTH_FAILED), APIErrorCode.AUTH_FAILED),
    ],
    ids=["unreachable", "key_refused"],
)
def test_a_failed_remote_list_gives_the_relay_error_and_not_a_refusal_of_the_plugin(
    monkeypatch: pytest.MonkeyPatch, listed: Any, code: APIErrorCode
) -> None:
    relay_list(monkeypatch, listed)
    with pytest.raises(APIError) as e:
        api_plan(RELAYED)
    assert (e.value.error_code, e.value.http_status) == (code, 424)
