"""Download job admission: one checked, merged and allowed job spec for a create and for a retry."""

import asyncio
import dataclasses
from types import SimpleNamespace

import pytest

from tests.drm_plugins import EXAMPLE
from unshackle.core import plugins
from unshackle.core.api import handlers, job_admission
from unshackle.core.api.errors import APIError
from unshackle.core.remote_protocol import APIErrorCode

pytestmark = pytest.mark.unit


@pytest.fixture
def server(monkeypatch, tmp_path):
    """A server with the EXAMPLE service installed and no serve or service config."""
    monkeypatch.setattr(handlers.config, "serve", {}, raising=False)
    monkeypatch.setattr(handlers.config, "services", {}, raising=False)
    monkeypatch.setattr(handlers.config.directories, "downloads", tmp_path)
    monkeypatch.setattr(handlers, "validate_service", lambda tag, request=None: "EXAMPLE")
    monkeypatch.setattr(handlers.Services, "load", lambda tag: SimpleNamespace())
    return tmp_path


def admit(body):
    return asyncio.run(job_admission.admit_job({"service": "example", "title_id": "t1", **body}))


def test_a_retry_admits_the_same_job_as_its_create(server):
    spec = admit({"workers": 4, "output_dir": "shows", "lang": ["en"]})
    again = admit(job_admission.resubmission(spec.service, spec.title_id, spec.params))
    assert again == spec
    assert spec.params["client_keys"] == ["lang", "output_dir", "workers"]
    assert spec.params["output_dir"] == str((server / "shows").resolve())


def test_a_job_from_an_older_client_with_the_removed_downloader_keys_is_admitted_without_them(server):
    from unshackle.commands.dl import dl
    from unshackle.core.dl_options import cast_dl_params

    spec = admit({"lang": ["en"], "native_downloader": True, "download_processes": 4})
    assert not {"native_downloader", "download_processes"} & cast_dl_params(dl.cli, spec.params).keys()


def test_a_retry_takes_the_server_defaults_of_today(server, monkeypatch):
    spec = admit({"lang": ["en"]})
    monkeypatch.setattr(handlers.config, "serve", {"workers": 9})
    again = admit(job_admission.resubmission(spec.service, spec.title_id, spec.params))
    assert again.params["workers"] == 9
    assert again.params["lang"] == ["en"]


def test_a_retry_whose_parameters_no_longer_pass_gets_the_refusal_of_a_create(server, monkeypatch, tmp_path_factory):
    spec = admit({"output_dir": "shows"})
    monkeypatch.setattr(handlers.config.directories, "downloads", tmp_path_factory.mktemp("moved"))
    with pytest.raises(APIError) as retried:
        admit(job_admission.resubmission(spec.service, spec.title_id, spec.params))
    with pytest.raises(APIError) as created:
        admit({"output_dir": spec.params["output_dir"]})
    assert retried.value.error_code is created.value.error_code is APIErrorCode.INVALID_PARAMETERS
    assert retried.value.message == created.value.message


def test_a_job_without_a_client_keys_stamp_resubmits_every_parameter_but_the_server_stamps():
    body = job_admission.resubmission("EXAMPLE", "t1", {"workers": 2, "server_proxy": True})
    assert body == {"workers": 2, "service": "EXAMPLE", "title_id": "t1"}


def test_the_server_proxy_stamp_comes_from_the_key_policy(server):
    assert admit({"server_proxy": True}).params["server_proxy"] is False


def test_a_profile_that_names_a_path_is_invalid_parameters(server):
    with pytest.raises(APIError) as ei:
        admit({"profile": "../x"})
    assert ei.value.error_code is APIErrorCode.INVALID_PARAMETERS
    assert ei.value.details == {"service": "EXAMPLE", "title_id": "t1"}


@pytest.mark.parametrize(("name", "maximum"), [("workers", 64), ("max_adaptive_workers", 64), ("downloads", 16)])
def test_a_client_count_has_a_maximum_that_an_operator_default_does_not(server, monkeypatch, name, maximum):
    assert admit({name: maximum}).params[name] == maximum
    with pytest.raises(APIError) as ei:
        admit({name: maximum + 1})
    assert ei.value.error_code is APIErrorCode.INVALID_PARAMETERS
    assert ei.value.message == f"{name} must be at most {maximum}"

    for serve, services in (({name: 100}, {}), ({}, {"EXAMPLE": {"dl": {name: 100}}})):
        monkeypatch.setattr(handlers.config, "serve", serve)
        monkeypatch.setattr(handlers.config, "services", services)
        spec = admit({})
        assert spec.params[name] == 100
        assert admit(job_admission.resubmission(spec.service, spec.title_id, spec.params)) == spec


def test_a_serve_default_that_dl_refuses_with_the_request_is_refused_at_create(server, monkeypatch):
    monkeypatch.setattr(handlers.config, "serve", {"sample": "120-180"})
    with pytest.raises(APIError) as ei:
        admit({"include_sample": True})
    assert ei.value.error_code is APIErrorCode.INVALID_PARAMETERS
    assert "--include-sample" in ei.value.message


@pytest.mark.parametrize(
    ("serve", "services", "body", "prefix"),
    [
        ({"workers": 0}, {}, {}, "serve: workers"),
        ({}, {"EXAMPLE": {"dl": {"imdb_id": "nope"}}}, {}, "services.EXAMPLE.dl: imdb_id"),
        ({"no_subs": "maybe"}, {}, {}, "serve: Invalid no_subs"),
        ({"wanted": "zz"}, {}, {}, "serve: Invalid wanted"),
        ({"all_drm": True}, {}, {"cdm": "dev"}, "all_drm needs a CDM"),
    ],
)
def test_a_bad_config_default_is_refused_at_admission(server, monkeypatch, serve, services, body, prefix):
    monkeypatch.setattr(handlers.config, "serve", serve)
    monkeypatch.setattr(handlers.config, "services", services)
    with pytest.raises(APIError) as ei:
        admit(body)
    assert ei.value.error_code is APIErrorCode.INVALID_PARAMETERS
    assert ei.value.message.startswith(prefix)


def test_a_bad_config_default_that_a_later_layer_replaces_is_not_read(server, monkeypatch):
    monkeypatch.setattr(handlers.config, "serve", {"workers": 0, "imdb_id": "nope"})
    monkeypatch.setattr(handlers.config, "services", {"EXAMPLE": {"dl": {"workers": 4, "tmdb_id": -3}}})
    params = admit({"imdb_id": "tt1", "tmdb_id": None}).params
    assert (params["workers"], params["imdb_id"]) == (4, "tt1")


@pytest.mark.parametrize(
    ("serve", "services"),
    [
        ({"plugin_drm": "exampledrm"}, {}),
        ({}, {"EXAMPLE": {"dl": {"plugin_drm": "exampledrm"}}}),
        ({"exampledrm": True}, {}),
        ({}, {"EXAMPLE": {"dl": {"exampledrm": True}}}),
    ],
    ids=["serve", "services", "serve_flag_word", "services_flag_word"],
)
def test_a_job_takes_plugin_drm_from_its_body_only(server, monkeypatch, serve, services):
    monkeypatch.setattr(
        plugins, "PLUGINS", {"exampledrm": dataclasses.replace(EXAMPLE, id="exampledrm", dl_flag="exampledrm")}
    )
    monkeypatch.setattr(handlers.config, "serve", serve)
    monkeypatch.setattr(handlers.config, "services", services)
    assert admit({}).params["plugin_drm"] is None
    assert admit({"plugin_drm": "exampledrm"}).params["plugin_drm"] == "exampledrm"


@pytest.mark.parametrize(("plugin_drm", "admitted"), [("madeup", True), ("typo", False)])
def test_a_relayed_job_takes_a_plugin_drm_that_the_remote_server_lists_for_the_service(
    server, monkeypatch, plugin_drm, admitted
):
    from tests.core.test_run_plan import LISTED, relay_list

    async def relay(data, request):
        return "box", {"tag": "EXAMPLE"}, {**data, "service": "EXAMPLE"}

    monkeypatch.setattr(handlers, "relay_target", relay)
    relay_list(monkeypatch, LISTED)
    body = {"remote": "box", "plugin_drm": plugin_drm}
    if admitted:
        assert admit(body).params["plugin_drm"] == "madeup"
        return
    with pytest.raises(APIError) as e:
        admit(body)
    assert e.value.error_code is APIErrorCode.INVALID_PARAMETERS


def test_a_relayed_job_does_not_read_the_local_service_defaults(server, monkeypatch):
    async def relay(data, request):
        return "box", {"tag": "EXAMPLE"}, {**data, "service": "EXAMPLE"}

    monkeypatch.setattr(handlers, "relay_target", relay)
    monkeypatch.setattr(handlers.config, "services", {"EXAMPLE": {"dl": {"workers": 0}}})
    assert admit({"remote": "box"}).params["workers"] is None


def test_config_defaults_in_their_cli_form_pass_and_are_stored_raw(server, monkeypatch):
    serve = {"lang": "en", "a_lang": "orig,-es", "latest_episodes": "3", "output_dir": "/elsewhere", "profile": "my p"}
    monkeypatch.setattr(handlers.config, "serve", serve)
    monkeypatch.setattr(handlers.config, "services", {"EXAMPLE": {"dl": {"quality": "1080p", "no_subs": "yes"}}})
    params = admit({}).params
    assert {k: params[k] for k in serve} == serve
    assert (params["quality"], params["no_subs"]) == ("1080p", "yes")


def test_a_relayed_retry_resubmits_only_what_the_client_sent(server, monkeypatch):
    async def relay(data, request):
        return "box", {"tag": "EXAMPLE"}, {**data, "service": "EXAMPLE"}

    monkeypatch.setattr(handlers, "relay_target", relay)
    monkeypatch.setattr(handlers.config, "serve", {"lang": "en", "workers": 8})
    spec = admit({"remote": "box", "quality": [1080]})
    assert spec.params["client_keys"] == ["quality", "remote"]
    monkeypatch.setattr(handlers.config, "serve", {"lang": "en", "workers": 2})
    again = admit(job_admission.resubmission(spec.service, spec.title_id, spec.params))
    assert again.params["workers"] == 2


def test_a_retry_refused_by_admission_queues_no_job(server, monkeypatch):
    from datetime import datetime

    from unshackle.core.api import download_manager as dm

    spec = admit({"output_dir": "shows"})
    job = SimpleNamespace(
        service=spec.service, title_id=spec.title_id, parameters=spec.params, status=dm.JobStatus.FAILED
    )
    created = []

    async def start_workers():
        return None

    manager = SimpleNamespace(
        get_job=lambda job_id: job,
        start_workers=start_workers,
        create_job=lambda *a, **k: (
            created.append(k) or SimpleNamespace(job_id="j", status=dm.JobStatus.QUEUED, created_time=datetime.now())
        ),
    )
    monkeypatch.setattr(dm, "get_download_manager", lambda: manager)
    monkeypatch.setattr(handlers, "owns_job", lambda job, request: True)
    monkeypatch.setattr(handlers.config.directories, "downloads", server / "moved")
    with pytest.raises(APIError) as ei:
        asyncio.run(handlers.retry_download_job_handler("j0"))
    assert ei.value.error_code is APIErrorCode.INVALID_PARAMETERS
    assert created == []
