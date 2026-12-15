"""Characterisation table: the device and DRM system each CDM ladder gives for one ``cdm`` config entry.

Device names start with the system they are for: ``wv_`` is Widevine, ``pr_`` is PlayReady. A stub is ``stub:wv`` or
``stub:pr``. Each answer tuple runs over the named systems of its column.
"""

import logging
import uuid
from collections.abc import Callable
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import unshackle.core.cdm as cdm_mod
from tests.lang_selection import test_kind_only_selection as harness
from unshackle.commands.dl import dl
from unshackle.core.api import handlers, server_keys
from unshackle.core.api.key_policy import KeyPolicy
from unshackle.core.api.session_log import SessionLogBuffer, SessionLogMirror
from unshackle.core.cdm.choice import choose_cdm, quality_key, reported_client, service_clients
from unshackle.core.cdm.detect import is_playready_cdm
from unshackle.core.config import Config
from unshackle.core.config import config as dl_config
from unshackle.core.config import restore_yaml_scalars

pytestmark = pytest.mark.unit

LOCAL = (None, "widevine", "playready", "pr")
SERVER = ("widevine", "playready", "wv")
LOADED = (None, "widevine", "playready")
TIER = {"devices": ["wv_tier"], "playready_devices": ["pr_tier"]}
DUAL = {"widevine": "wv_dev", "playready": "pr_dev"}
BY_CLIENT = {"tv": "pr_tv", "web": "wv_web", "default": "wv_def"}

ROWS: dict[str, tuple[dict, str | None, dict | None]] = {
    "string widevine": ({"EXAMPLE": "wv_dev"}, None, None),
    "string playready": ({"EXAMPLE": "pr_dev"}, None, None),
    "profile mapping, no profile": ({"EXAMPLE": {"alice": "pr_alice", "default": "wv_dev"}}, None, None),
    # drift, not changed: the licence and stub answers ignore the profile that the load answer follows
    "profile mapping, named profile": ({"EXAMPLE": {"alice": "pr_alice", "default": "wv_dev"}}, "alice", None),
    # drift, not changed: the stub takes the first value of the entry, the load and licence answers cdm.default
    "profile mapping, other profile, cdm.default": (
        {"EXAMPLE": {"alice": "pr_alice"}, "default": "wv_def"},
        "bob",
        None,
    ),
    # drift, not changed: a playready client gets a widevine stub here, but a playready stub for a widevine string
    "widevine only": ({"EXAMPLE": {"widevine": "wv_dev"}}, None, None),
    "playready only": ({"EXAMPLE": {"playready": "pr_dev"}}, None, None),
    "dual, widevine first": ({"EXAMPLE": DUAL}, None, None),
    "dual, playready first": ({"EXAMPLE": {"playready": "pr_dev", "widevine": "wv_dev"}}, None, None),
    "dual, keys in mixed case": ({"example": {"PlayReady": "pr_dev", "Widevine": "wv_dev"}}, None, None),
    # drift, not changed: two keys settle no system, but with one device the entry does not follow the client
    "dual, playready empty": ({"EXAMPLE": {"widevine": "wv_dev", "playready": None}}, None, None),
    "dual, playready first and empty": ({"EXAMPLE": {"playready": None, "widevine": "wv_dev"}}, None, None),
    # drift, not changed: dl has no playready device here, the licence answer takes the entry's default
    "widevine and a default device": ({"EXAMPLE": {"widevine": "wv_dev", "default": "pr_dev"}}, None, None),
    "default entry string": ({"default": "pr_def"}, None, None),
    "default entry dual": ({"default": {"widevine": "wv_def", "playready": "pr_def"}}, None, None),
    # drift, not changed: the short form "pr" reaches the stub unread and gives a widevine stub
    "default entry widevine only": ({"default": {"widevine": "wv_def"}}, None, None),
    # drift, not changed: as above, the stub reads the first tier
    "quality tiers, cdm.default": (
        {"EXAMPLE": {"<=1080": "wv_tier1", ">1080": "wv_tier2"}, "default": "pr_def"},
        None,
        None,
    ),
    "quality tiers, no default": ({"EXAMPLE": {"<=1080": "wv_tier1", ">1080": "pr_tier2"}}, None, None),
    "quality key read as a number": (
        restore_yaml_scalars({"cdm": {"EXAMPLE": {1080: "wv_dev", "default": "pr_dev"}}})["cdm"],
        None,
        None,
    ),
    "missing entry": ({"OTHER": "pr_other"}, None, None),
    "per-key view replaces the entry": ({"EXAMPLE": DUAL, "OTHER": "wv_other"}, None, {"EXAMPLE": "pr_key"}),
    "per-key view, other service": ({"EXAMPLE": "wv_dev", "OTHER": "wv_other"}, None, {"OTHER": "pr_key"}),
    "per-key view, dual": ({"EXAMPLE": "wv_dev"}, None, {"EXAMPLE": DUAL}),
    "client mapping, no client": ({"EXAMPLE": BY_CLIENT}, None, None),
    "client mapping, client tv": ({"EXAMPLE": BY_CLIENT}, None, None),
    "client mapping, client in other case": ({"EXAMPLE": BY_CLIENT}, None, None),
    "client mapping, unknown client": ({"EXAMPLE": BY_CLIENT}, None, None),
    "client mapping, other profile": ({"EXAMPLE": BY_CLIENT}, "bob", None),
    # drift, not changed: the profile beats the client in the load answers, the licence answers ignore the profile
    "client mapping, profile beats client": ({"EXAMPLE": BY_CLIENT}, "web", None),
    "client mapping, no default, cdm.default": ({"EXAMPLE": {"tv": "pr_tv"}, "default": "wv_def"}, None, None),
    "client mapping, per-key view": ({"EXAMPLE": "wv_dev"}, None, {"EXAMPLE": BY_CLIENT}),
    "dual ignores the client": ({"EXAMPLE": {**DUAL, "tv": "pr_tv"}}, None, None),
}

CLIENTS = {
    "client mapping, client tv": "tv",
    "client mapping, client in other case": "TV",
    "client mapping, unknown client": "box",
    "client mapping, other profile": "tv",
    "client mapping, profile beats client": "tv",
    "client mapping, no default, cdm.default": "tv",
    "client mapping, per-key view": "tv",
    "dual ignores the client": "tv",
}


@pytest.fixture
def devices(monkeypatch: pytest.MonkeyPatch) -> None:
    """A device loads as its own name, and its name says its DRM system in place of a device file."""
    monkeypatch.setitem(cdm_mod.__dict__, "load_cdm", lambda name, **_: name)
    monkeypatch.setattr(handlers, "device_system", lambda name, _: {"wv": "widevine", "pr": "playready"}.get(name[:2]))
    monkeypatch.setattr(
        server_keys, "device_system", lambda name, _: {"wv": "widevine", "pr": "playready"}.get(name[:2])
    )


def shown(value: Any) -> Any:
    """A loaded device as its name, a stub as its system, an error as its class name."""
    if value is None or isinstance(value, (str, bool, list, tuple)):
        return value
    return "stub:pr" if is_playready_cdm(value) else "stub:wv"


def attempt(answer: Callable[[], Any]) -> Any:
    """What ``answer`` gives, with an error shown as its class name."""
    try:
        return shown(answer())
    except Exception as error:
        return type(error).__name__


def each(systems: tuple, answer: Callable[[Any], Any]) -> tuple:
    """``answer`` for each named system."""
    return tuple(attempt(partial(answer, system)) for system in systems)


def answers(
    monkeypatch: pytest.MonkeyPatch, cdm: dict, profile: str | None, key_cdm: dict | None, client: str | None = None
) -> dict:
    """What every ladder answers for one config row, for a service that reports ``client`` in ``cdm_client``.

    ``carried`` and ``reply`` order the systems for a track that carries PlayReady: per client system, and for
    the tracks reply per loaded device system, None being a session the server CDM does not license.
    """
    monkeypatch.setattr(handlers.config, "cdm", cdm, raising=False)
    user = {**TIER, **({"cdm": key_cdm} if key_cdm else {})}
    policy = KeyPolicy(user)
    candidates = server_keys.server_drm_candidates
    view = policy.cdm_config()
    cmd = dl.__new__(dl)
    cmd.vaults = None
    kinds = attempt(lambda: choose_cdm(cdm, "EXAMPLE").clients)
    cmd.title_source = SimpleNamespace(cdm_client=client, cdm_clients=kinds if isinstance(kinds, tuple) else ())
    track = SimpleNamespace(drm_preference=None)
    playready_track = SimpleNamespace(drm=[type("PlayReady", (), {})()])
    return {
        "dl": each(LOCAL, lambda s: cmd.get_cdm("EXAMPLE", profile, drm=s)),
        "load": each(LOCAL, lambda s: handlers.load_full_cdm("EXAMPLE", profile, s, view, cdm_client=client)),
        "stub": each(LOCAL, lambda s: handlers.resolve_server_cdm("EXAMPLE", profile, s, view)),
        "device": each(SERVER, lambda s: server_keys.resolve_device_name(policy, s, "EXAMPLE", client)),
        "settled": attempt(lambda: server_keys.detect_cdm_type_for_service("EXAMPLE", view, client)),
        "both": attempt(lambda: choose_cdm(view.cdm, "EXAMPLE").both),
        "clients": attempt(lambda: choose_cdm(view.cdm, "EXAMPLE").clients),
        "candidates": each(SERVER, lambda s: candidates("EXAMPLE", policy, s, [track], cdm_client=client)),
        "carried": each(SERVER, lambda s: candidates("EXAMPLE", policy, s, [playready_track], cdm_client=client)),
        "reply": each(LOADED, lambda s: candidates("EXAMPLE", policy, "", [playready_track], s, client)),
    }


EXPECTED: dict[str, dict[str, Any]] = {
    "string widevine": {
        "dl": ("wv_dev", "wv_dev", "wv_dev", "wv_dev"),
        "load": ("wv_dev", "wv_dev", "stub:pr", "stub:pr"),
        "stub": ("stub:wv", "stub:wv", "stub:wv", "stub:wv"),
        "device": ("wv_dev", "wv_dev", "wv_dev"),
        "settled": "widevine",
        "both": False,
        "clients": (),
        "candidates": (["widevine"], ["widevine"], ["widevine"]),
        "carried": (["widevine"], ["widevine"], ["widevine"]),
        "reply": (["widevine"], ["widevine"], ["widevine"]),
    },
    "string playready": {
        "dl": ("pr_dev", "pr_dev", "pr_dev", "pr_dev"),
        "load": ("pr_dev", "stub:wv", "pr_dev", "pr_dev"),
        "stub": ("stub:pr", "stub:pr", "stub:pr", "stub:pr"),
        "device": ("pr_dev", "pr_dev", "pr_dev"),
        "settled": "playready",
        "both": False,
        "clients": (),
        "candidates": (["playready"], ["playready"], ["playready"]),
        "carried": (["playready"], ["playready"], ["playready"]),
        "reply": (["playready"], ["playready"], ["playready"]),
    },
    "profile mapping, no profile": {
        "dl": ("wv_dev", "wv_dev", "wv_dev", "wv_dev"),
        "load": ("wv_dev", "wv_dev", "stub:pr", "stub:pr"),
        "stub": ("stub:wv", "stub:wv", "stub:wv", "stub:wv"),
        "device": ("wv_dev", "wv_dev", "wv_dev"),
        "settled": "widevine",
        "both": False,
        "clients": ("alice",),
        "candidates": (["widevine"], ["widevine"], ["widevine"]),
        "carried": (["widevine"], ["widevine"], ["widevine"]),
        "reply": (["widevine"], ["widevine"], ["widevine"]),
    },
    "profile mapping, named profile": {
        "dl": ("pr_alice", "pr_alice", "pr_alice", "pr_alice"),
        "load": ("pr_alice", "stub:wv", "pr_alice", "pr_alice"),
        "stub": ("stub:wv", "stub:wv", "stub:wv", "stub:wv"),
        "device": ("wv_dev", "wv_dev", "wv_dev"),
        "settled": "widevine",
        "both": False,
        "clients": ("alice",),
        "candidates": (["widevine"], ["widevine"], ["widevine"]),
        "carried": (["widevine"], ["widevine"], ["widevine"]),
        "reply": (["widevine"], ["widevine"], ["widevine"]),
    },
    "profile mapping, other profile, cdm.default": {
        "dl": ("wv_def", "wv_def", "wv_def", "wv_def"),
        "load": ("wv_def", "wv_def", "stub:pr", "stub:pr"),
        "stub": ("stub:pr", "stub:pr", "stub:pr", "stub:pr"),
        "device": ("wv_def", "wv_def", "wv_def"),
        "settled": "widevine",
        "both": False,
        "clients": ("alice",),
        "candidates": (["widevine"], ["widevine"], ["widevine"]),
        "carried": (["widevine"], ["widevine"], ["widevine"]),
        "reply": (["widevine"], ["widevine"], ["widevine"]),
    },
    "widevine only": {
        "dl": ("wv_dev", "wv_dev", None, None),
        "load": ("wv_dev", "wv_dev", "stub:wv", "stub:wv"),
        "stub": ("stub:wv", "stub:wv", "stub:wv", "stub:wv"),
        "device": ("wv_dev", "pr_tier", "wv_tier"),
        "settled": "widevine",
        "both": False,
        "clients": (),
        "candidates": (["widevine", "playready"], ["widevine", "playready"], ["widevine", "playready"]),
        "carried": (["widevine", "playready"], ["widevine", "playready"], ["widevine", "playready"]),
        "reply": (["widevine", "playready"], ["widevine", "playready"], ["widevine", "playready"]),
    },
    "playready only": {
        "dl": ("pr_dev", "pr_dev", "pr_dev", "pr_dev"),
        "load": ("pr_dev", "stub:wv", "pr_dev", "pr_dev"),
        "stub": ("stub:pr", "stub:pr", "stub:pr", "stub:pr"),
        "device": ("wv_tier", "pr_dev", "wv_tier"),
        "settled": "playready",
        "both": False,
        "clients": (),
        "candidates": (["playready", "widevine"], ["playready", "widevine"], ["playready", "widevine"]),
        "carried": (["playready", "widevine"], ["playready", "widevine"], ["playready", "widevine"]),
        "reply": (["playready", "widevine"], ["playready", "widevine"], ["playready", "widevine"]),
    },
    "dual, widevine first": {
        "dl": ("wv_dev", "wv_dev", "pr_dev", "pr_dev"),
        "load": ("wv_dev", "wv_dev", "pr_dev", "pr_dev"),
        "stub": ("stub:wv", "stub:wv", "stub:wv", "stub:wv"),
        "device": ("wv_dev", "pr_dev", "wv_tier"),
        "settled": None,
        "both": True,
        "clients": (),
        "candidates": (["widevine", "playready"], ["playready", "widevine"], ["widevine", "playready"]),
        "carried": (["widevine", "playready"], ["playready", "widevine"], ["playready", "widevine"]),
        "reply": (["playready", "widevine"], ["widevine", "playready"], ["playready", "widevine"]),
    },
    "dual, playready first": {
        "dl": ("pr_dev", "wv_dev", "pr_dev", "pr_dev"),
        "load": ("pr_dev", "wv_dev", "pr_dev", "pr_dev"),
        "stub": ("stub:pr", "stub:pr", "stub:pr", "stub:pr"),
        "device": ("wv_dev", "pr_dev", "wv_tier"),
        "settled": None,
        "both": True,
        "clients": (),
        "candidates": (["widevine", "playready"], ["playready", "widevine"], ["widevine", "playready"]),
        "carried": (["widevine", "playready"], ["playready", "widevine"], ["playready", "widevine"]),
        "reply": (["playready", "widevine"], ["widevine", "playready"], ["playready", "widevine"]),
    },
    "dual, keys in mixed case": {
        "dl": ("pr_dev", "wv_dev", "pr_dev", "pr_dev"),
        "load": ("pr_dev", "wv_dev", "pr_dev", "pr_dev"),
        "stub": ("stub:pr", "stub:pr", "stub:pr", "stub:pr"),
        "device": ("wv_dev", "pr_dev", "wv_tier"),
        "settled": None,
        "both": True,
        "clients": (),
        "candidates": (["widevine", "playready"], ["playready", "widevine"], ["widevine", "playready"]),
        "carried": (["widevine", "playready"], ["playready", "widevine"], ["playready", "widevine"]),
        "reply": (["playready", "widevine"], ["widevine", "playready"], ["playready", "widevine"]),
    },
    "dual, playready empty": {
        "dl": ("wv_dev", "wv_dev", None, None),
        "load": ("wv_dev", "wv_dev", "stub:wv", "stub:wv"),
        "stub": ("stub:wv", "stub:wv", "stub:wv", "stub:wv"),
        "device": ("wv_dev", "pr_tier", "wv_tier"),
        "settled": None,
        "both": False,
        "clients": (),
        "candidates": (["widevine", "playready"], ["playready", "widevine"], ["widevine", "playready"]),
        "carried": (["playready", "widevine"], ["playready", "widevine"], ["playready", "widevine"]),
        "reply": (["playready", "widevine"], ["playready", "widevine"], ["playready", "widevine"]),
    },
    "dual, playready first and empty": {
        "dl": (None, "wv_dev", None, None),
        "load": ("stub:wv", "wv_dev", "stub:wv", "stub:wv"),
        "stub": ("stub:wv", "stub:wv", "stub:wv", "stub:wv"),
        "device": ("wv_dev", "pr_tier", "wv_tier"),
        "settled": None,
        "both": False,
        "clients": (),
        "candidates": (["widevine", "playready"], ["playready", "widevine"], ["widevine", "playready"]),
        "carried": (["playready", "widevine"], ["playready", "widevine"], ["playready", "widevine"]),
        "reply": (["playready", "widevine"], ["playready", "widevine"], ["playready", "widevine"]),
    },
    "widevine and a default device": {
        "dl": ("wv_dev", "wv_dev", None, None),
        "load": ("wv_dev", "wv_dev", "stub:wv", "stub:wv"),
        "stub": ("stub:wv", "stub:wv", "stub:wv", "stub:wv"),
        "device": ("wv_dev", "pr_dev", "pr_dev"),
        "settled": "widevine",
        "both": False,
        "clients": (),
        "candidates": (["widevine", "playready"], ["widevine", "playready"], ["widevine", "playready"]),
        "carried": (["widevine", "playready"], ["widevine", "playready"], ["widevine", "playready"]),
        "reply": (["widevine", "playready"], ["widevine", "playready"], ["widevine", "playready"]),
    },
    "default entry string": {
        "dl": ("pr_def", "pr_def", "pr_def", "pr_def"),
        "load": ("pr_def", "stub:wv", "pr_def", "pr_def"),
        "stub": (None, "stub:wv", "stub:pr", "stub:wv"),
        "device": ("wv_tier", "pr_tier", "wv_tier"),
        "settled": None,
        "both": False,
        "clients": (),
        "candidates": (["widevine", "playready"], ["playready", "widevine"], ["widevine", "playready"]),
        "carried": (["playready", "widevine"], ["playready", "widevine"], ["playready", "widevine"]),
        "reply": (["playready", "widevine"], ["playready", "widevine"], ["playready", "widevine"]),
    },
    "default entry dual": {
        "dl": ("wv_def", "wv_def", "pr_def", "pr_def"),
        "load": ("wv_def", "wv_def", "pr_def", "pr_def"),
        "stub": (None, "stub:wv", "stub:pr", "stub:wv"),
        "device": ("wv_tier", "pr_tier", "wv_tier"),
        "settled": None,
        "both": True,
        "clients": (),
        "candidates": (["widevine", "playready"], ["playready", "widevine"], ["widevine", "playready"]),
        "carried": (["widevine", "playready"], ["playready", "widevine"], ["playready", "widevine"]),
        "reply": (["playready", "widevine"], ["widevine", "playready"], ["playready", "widevine"]),
    },
    "default entry widevine only": {
        "dl": ("wv_def", "wv_def", None, None),
        "load": ("wv_def", "wv_def", "stub:pr", "stub:wv"),
        "stub": (None, "stub:wv", "stub:pr", "stub:wv"),
        "device": ("wv_tier", "pr_tier", "wv_tier"),
        "settled": None,
        "both": False,
        "clients": (),
        "candidates": (["widevine", "playready"], ["playready", "widevine"], ["widevine", "playready"]),
        "carried": (["playready", "widevine"], ["playready", "widevine"], ["playready", "widevine"]),
        "reply": (["playready", "widevine"], ["playready", "widevine"], ["playready", "widevine"]),
    },
    "quality tiers, cdm.default": {
        "dl": ("pr_def", "pr_def", "pr_def", "pr_def"),
        "load": ("pr_def", "stub:wv", "pr_def", "pr_def"),
        "stub": ("stub:wv", "stub:wv", "stub:wv", "stub:wv"),
        "device": ("pr_def", "pr_def", "pr_def"),
        "settled": "playready",
        "both": False,
        "clients": (),
        "candidates": (["playready"], ["playready"], ["playready"]),
        "carried": (["playready"], ["playready"], ["playready"]),
        "reply": (["playready"], ["playready"], ["playready"]),
    },
    "quality tiers, no default": {
        "dl": (None, None, None, None),
        "load": ("stub:wv", "stub:wv", "stub:wv", "stub:wv"),
        "stub": ("stub:wv", "stub:wv", "stub:wv", "stub:wv"),
        "device": ("wv_tier", "pr_tier", "wv_tier"),
        "settled": None,
        "both": False,
        "clients": (),
        "candidates": (["widevine", "playready"], ["playready", "widevine"], ["widevine", "playready"]),
        "carried": (["playready", "widevine"], ["playready", "widevine"], ["playready", "widevine"]),
        "reply": (["playready", "widevine"], ["playready", "widevine"], ["playready", "widevine"]),
    },
    "quality key read as a number": {
        "dl": ("pr_dev", "pr_dev", "pr_dev", "pr_dev"),
        "load": ("pr_dev", "stub:wv", "pr_dev", "pr_dev"),
        "stub": ("stub:pr", "stub:pr", "stub:pr", "stub:pr"),
        "device": ("pr_dev", "pr_dev", "pr_dev"),
        "settled": "playready",
        "both": False,
        "clients": (),
        "candidates": (["playready"], ["playready"], ["playready"]),
        "carried": (["playready"], ["playready"], ["playready"]),
        "reply": (["playready"], ["playready"], ["playready"]),
    },
    "missing entry": {
        "dl": (None, None, None, None),
        "load": (None, "stub:wv", "stub:pr", "stub:wv"),
        "stub": (None, "stub:wv", "stub:pr", "stub:wv"),
        "device": ("wv_tier", "pr_tier", "wv_tier"),
        "settled": None,
        "both": False,
        "clients": (),
        "candidates": (["widevine", "playready"], ["playready", "widevine"], ["widevine", "playready"]),
        "carried": (["playready", "widevine"], ["playready", "widevine"], ["playready", "widevine"]),
        "reply": (["playready", "widevine"], ["playready", "widevine"], ["playready", "widevine"]),
    },
    "per-key view replaces the entry": {
        "dl": ("wv_dev", "wv_dev", "pr_dev", "pr_dev"),
        "load": ("pr_key", "stub:wv", "pr_key", "pr_key"),
        "stub": ("stub:pr", "stub:pr", "stub:pr", "stub:pr"),
        "device": ("pr_key", "pr_key", "pr_key"),
        "settled": "playready",
        "both": False,
        "clients": (),
        "candidates": (["playready"], ["playready"], ["playready"]),
        "carried": (["playready"], ["playready"], ["playready"]),
        "reply": (["playready"], ["playready"], ["playready"]),
    },
    "per-key view, other service": {
        "dl": ("wv_dev", "wv_dev", "wv_dev", "wv_dev"),
        "load": ("wv_dev", "wv_dev", "stub:pr", "stub:pr"),
        "stub": ("stub:wv", "stub:wv", "stub:wv", "stub:wv"),
        "device": ("wv_dev", "wv_dev", "wv_dev"),
        "settled": "widevine",
        "both": False,
        "clients": (),
        "candidates": (["widevine"], ["widevine"], ["widevine"]),
        "carried": (["widevine"], ["widevine"], ["widevine"]),
        "reply": (["widevine"], ["widevine"], ["widevine"]),
    },
    "per-key view, dual": {
        "dl": ("wv_dev", "wv_dev", "wv_dev", "wv_dev"),
        "load": ("wv_dev", "wv_dev", "pr_dev", "pr_dev"),
        "stub": ("stub:wv", "stub:wv", "stub:wv", "stub:wv"),
        "device": ("wv_dev", "pr_dev", "wv_tier"),
        "settled": None,
        "both": True,
        "clients": (),
        "candidates": (["widevine", "playready"], ["playready", "widevine"], ["widevine", "playready"]),
        "carried": (["widevine", "playready"], ["playready", "widevine"], ["playready", "widevine"]),
        "reply": (["playready", "widevine"], ["widevine", "playready"], ["playready", "widevine"]),
    },
    "client mapping, no client": {
        "dl": ("wv_def", "wv_def", "wv_def", "wv_def"),
        "load": ("wv_def", "wv_def", "stub:pr", "stub:pr"),
        "stub": ("stub:wv", "stub:wv", "stub:wv", "stub:wv"),
        "device": ("wv_def", "wv_def", "wv_def"),
        "settled": "widevine",
        "both": False,
        "clients": ("tv", "web"),
        "candidates": (["widevine"], ["widevine"], ["widevine"]),
        "carried": (["widevine"], ["widevine"], ["widevine"]),
        "reply": (["widevine"], ["widevine"], ["widevine"]),
    },
    "client mapping, client tv": {
        "dl": ("pr_tv", "pr_tv", "pr_tv", "pr_tv"),
        "load": ("pr_tv", "stub:wv", "pr_tv", "pr_tv"),
        "stub": ("stub:wv", "stub:wv", "stub:wv", "stub:wv"),
        "device": ("pr_tv", "pr_tv", "pr_tv"),
        "settled": "playready",
        "both": False,
        "clients": ("tv", "web"),
        "candidates": (["playready"], ["playready"], ["playready"]),
        "carried": (["playready"], ["playready"], ["playready"]),
        "reply": (["playready"], ["playready"], ["playready"]),
    },
    "client mapping, client in other case": {
        "dl": ("pr_tv", "pr_tv", "pr_tv", "pr_tv"),
        "load": ("pr_tv", "stub:wv", "pr_tv", "pr_tv"),
        "stub": ("stub:wv", "stub:wv", "stub:wv", "stub:wv"),
        "device": ("pr_tv", "pr_tv", "pr_tv"),
        "settled": "playready",
        "both": False,
        "clients": ("tv", "web"),
        "candidates": (["playready"], ["playready"], ["playready"]),
        "carried": (["playready"], ["playready"], ["playready"]),
        "reply": (["playready"], ["playready"], ["playready"]),
    },
    "client mapping, unknown client": {
        "dl": ("wv_def", "wv_def", "wv_def", "wv_def"),
        "load": ("wv_def", "wv_def", "stub:pr", "stub:pr"),
        "stub": ("stub:wv", "stub:wv", "stub:wv", "stub:wv"),
        "device": ("wv_def", "wv_def", "wv_def"),
        "settled": "widevine",
        "both": False,
        "clients": ("tv", "web"),
        "candidates": (["widevine"], ["widevine"], ["widevine"]),
        "carried": (["widevine"], ["widevine"], ["widevine"]),
        "reply": (["widevine"], ["widevine"], ["widevine"]),
    },
    "client mapping, other profile": {
        "dl": ("pr_tv", "pr_tv", "pr_tv", "pr_tv"),
        "load": ("pr_tv", "stub:wv", "pr_tv", "pr_tv"),
        "stub": ("stub:wv", "stub:wv", "stub:wv", "stub:wv"),
        "device": ("pr_tv", "pr_tv", "pr_tv"),
        "settled": "playready",
        "both": False,
        "clients": ("tv", "web"),
        "candidates": (["playready"], ["playready"], ["playready"]),
        "carried": (["playready"], ["playready"], ["playready"]),
        "reply": (["playready"], ["playready"], ["playready"]),
    },
    "client mapping, profile beats client": {
        "dl": ("wv_web", "wv_web", "wv_web", "wv_web"),
        "load": ("wv_web", "wv_web", "stub:pr", "stub:pr"),
        "stub": ("stub:wv", "stub:wv", "stub:wv", "stub:wv"),
        "device": ("pr_tv", "pr_tv", "pr_tv"),
        "settled": "playready",
        "both": False,
        "clients": ("tv", "web"),
        "candidates": (["playready"], ["playready"], ["playready"]),
        "carried": (["playready"], ["playready"], ["playready"]),
        "reply": (["playready"], ["playready"], ["playready"]),
    },
    "client mapping, no default, cdm.default": {
        "dl": ("pr_tv", "pr_tv", "pr_tv", "pr_tv"),
        "load": ("pr_tv", "stub:wv", "pr_tv", "pr_tv"),
        "stub": ("stub:pr", "stub:pr", "stub:pr", "stub:pr"),
        "device": ("pr_tv", "pr_tv", "pr_tv"),
        "settled": "playready",
        "both": False,
        "clients": ("tv",),
        "candidates": (["playready"], ["playready"], ["playready"]),
        "carried": (["playready"], ["playready"], ["playready"]),
        "reply": (["playready"], ["playready"], ["playready"]),
    },
    "client mapping, per-key view": {
        "dl": ("wv_dev", "wv_dev", "wv_dev", "wv_dev"),
        "load": ("pr_tv", "stub:wv", "pr_tv", "pr_tv"),
        "stub": ("stub:wv", "stub:wv", "stub:wv", "stub:wv"),
        "device": ("pr_tv", "pr_tv", "pr_tv"),
        "settled": "playready",
        "both": False,
        "clients": ("tv", "web"),
        "candidates": (["playready"], ["playready"], ["playready"]),
        "carried": (["playready"], ["playready"], ["playready"]),
        "reply": (["playready"], ["playready"], ["playready"]),
    },
    "dual ignores the client": {
        "dl": ("wv_dev", "wv_dev", "pr_dev", "pr_dev"),
        "load": ("wv_dev", "wv_dev", "pr_dev", "pr_dev"),
        "stub": ("stub:wv", "stub:wv", "stub:wv", "stub:wv"),
        "device": ("wv_dev", "pr_dev", "wv_tier"),
        "settled": None,
        "both": True,
        "clients": (),
        "candidates": (["widevine", "playready"], ["playready", "widevine"], ["widevine", "playready"]),
        "carried": (["widevine", "playready"], ["playready", "widevine"], ["playready", "widevine"]),
        "reply": (["playready", "widevine"], ["widevine", "playready"], ["playready", "widevine"]),
    },
}


@pytest.mark.parametrize("name", ROWS)
def test_each_ladder_gives_the_pinned_choice(monkeypatch: pytest.MonkeyPatch, devices: None, name: str) -> None:
    cdm, profile, key_cdm = ROWS[name]
    assert answers(monkeypatch, cdm, profile, key_cdm, CLIENTS.get(name)) == EXPECTED[name]


HEIGHTS: dict[str, tuple[dict, int, str]] = {
    "exact height first": ({">=720": "wv_ge", "<=1080": "wv_le", "1080": "wv_exact"}, 1080, "wv_exact"),
    "highest lower bound": ({">=720": "wv_720", ">1080": "wv_1080", "<=2160": "wv_le"}, 2160, "wv_1080"),
    "lowest upper bound": ({"<=2160": "wv_2160", "<1080": "wv_1080"}, 720, "wv_1080"),
    "open bound": ({">1080": "wv_gt", "default": "wv_default"}, 1080, "wv_default"),
    "empty value ends the search": ({"1080": None, ">=720": "wv_720", "default": "wv_default"}, 1080, "wv_default"),
    "device per system": ({">=720": {"playready": "pr_dev", "widevine": "wv_dev"}}, 1080, "pr_dev"),
    "malformed height": ({"<=1080p": "wv_tier", "default": "wv_default"}, 1080, "ValueError"),
}


@pytest.mark.parametrize("row", HEIGHTS)
def test_dl_and_a_remote_session_read_the_quality_keys_alike(
    devices: None, monkeypatch: pytest.MonkeyPatch, row: str
) -> None:
    """Only a malformed height differs: dl stops, a remote session keeps the entry's default."""
    entry, height, device = HEIGHTS[row]
    monkeypatch.setattr(handlers.config, "cdm", {"EXAMPLE": entry}, raising=False)
    cmd = dl.__new__(dl)
    cmd.vaults, cmd.log = None, logging.getLogger("test")
    view = KeyPolicy({}, quality=height).cdm_config()

    assert attempt(lambda: cmd.get_cdm("EXAMPLE", quality=height)) == device
    assert handlers.load_full_cdm("EXAMPLE", None, None, view) == device.replace("ValueError", "wv_default")


class TvService(harness.FakeService):
    """A service that learns in ``get_tracks`` that it uses its TV API."""

    def get_tracks(self, title: Any) -> Any:
        self.cdm_client, self.cdm_clients = "tv", ("tv",)
        return super().get_tracks(title)


@pytest.fixture
def run_devices(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The devices of a dl run of the service FAKE on a client-keyed entry, which starts on ``wv_def``."""
    loaded = {
        name: SimpleNamespace(is_remote_cdm=True, is_playready=name.startswith("pr"), label=name, device_name=name)
        for name in ("pr_tv", "wv_def")
    }
    monkeypatch.setitem(cdm_mod.__dict__, "load_cdm", lambda name, **_: loaded[name])
    monkeypatch.setattr(dl_config, "cdm", {"FAKE": BY_CLIENT})
    monkeypatch.setattr(harness.Harness, "cdm", loaded["wv_def"], raising=False)
    monkeypatch.setattr(harness.Harness, "_cdm_cache", {}, raising=False)
    return loaded


def test_a_client_the_service_reports_in_get_tracks_picks_the_device_of_the_title(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, run_devices: dict[str, Any]
) -> None:
    """The run loads the entry's default, then the title gets the device of the client the service reports."""
    harness.run(
        monkeypatch, caplog, {1: {}}, service=TvService({1: {}}), to_end=True, skip_dl=True, log_level=logging.INFO
    )

    assert "Loaded PlayReady Remote CDM for service client tv: pr_tv" in caplog.text


def test_the_server_licence_route_reads_the_client_of_the_session_service_at_licence_time(devices: None) -> None:
    policy = KeyPolicy({**TIER, "cdm": {"EXAMPLE": BY_CLIENT}})
    service = SimpleNamespace(cdm_client="tv", cdm_clients=("tv", "web"), ctx=None)
    session = SimpleNamespace(
        licensing=SimpleNamespace(vault_only=False, server_cdm=True), service_tag="EXAMPLE", service_instance=service
    )
    track = SimpleNamespace(drm_preference=None, drm=[])

    assert server_keys.licence_candidates(session, policy, "", track) == ["playready"]
    service.cdm_client = "web"
    assert server_keys.licence_candidates(session, policy, "", track) == ["widevine"]


class LoginService(harness.FakeService):
    """A service that reports the client kind in ``__init__`` or in ``authenticate``, and records the device it reads."""

    def __init__(self, when: str, cdm: Any) -> None:
        super().__init__({1: {}})
        self.when, self.seen, self.cdm_clients = when, {}, ("tv",)
        self.ctx = SimpleNamespace(obj=SimpleNamespace(cdm=cdm), parent=None)
        if when == "init":
            self.cdm_client = "tv"

    def authenticate(self, cookies: Any = None, credential: Any = None) -> None:
        self.seen["authenticate"] = self.ctx.obj.cdm.label
        if self.when == "authenticate":
            self.cdm_client = "tv"

    def get_titles(self) -> Any:
        self.seen["titles"] = self.ctx.obj.cdm.label
        return super().get_titles()


@pytest.mark.parametrize("when", ["init", "authenticate"])
def test_a_client_the_service_reports_before_its_titles_is_the_device_it_reads(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, run_devices: dict[str, Any], when: str
) -> None:
    service = LoginService(when, run_devices["wv_def"])

    harness.run(monkeypatch, caplog, {1: {}}, service=service)

    assert service.seen == {"authenticate": "pr_tv" if when == "init" else "wv_def", "titles": "pr_tv"}


def test_the_server_licence_of_a_track_loads_the_device_of_the_session_service_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pywidevine.pssh import PSSH

    asked: list[tuple] = []

    def refuse(*args: Any) -> str:
        asked.append(args)
        raise LookupError

    monkeypatch.setattr(server_keys, "resolve_device_name", refuse)
    pssh = PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=[uuid.UUID(int=1)]).dumps()
    service = SimpleNamespace(cdm_client="tv", cdm_clients=("tv",))
    with pytest.raises(LookupError):
        server_keys.handle_single_server_cdm(service, None, SimpleNamespace(drm=[]), pssh, "widevine", KeyPolicy({}))
    assert asked[0][1:] == ("widevine", "SimpleNamespace", "tv")


def follower(client: str | None, remote: bool = False) -> Any:
    """A dl of the service EXAMPLE on the entry ``{tv: pr_tv}``, whose service reports ``client``, after its first follow."""
    cmd = dl.__new__(dl)
    cmd.vaults, cmd.log, cmd.service, cmd.profile, cmd.cdm_override = (
        None,
        logging.getLogger("test"),
        "EXAMPLE",
        None,
        None,
    )
    cmd.cdm, cmd.log_loaded_cdm = None, lambda *args: None
    cmd._remote_service = SimpleNamespace() if remote else None
    cmd.title_source = SimpleNamespace(
        cdm_client=client, cdm_clients=("tv",), ctx=SimpleNamespace(obj=SimpleNamespace(cdm="start"))
    )
    cmd.follow_cdm_client()
    return cmd


@pytest.mark.parametrize("remote", [False, True], ids=["local", "remote"])
def test_a_client_kind_with_no_device_leaves_the_run_with_no_device(
    monkeypatch: pytest.MonkeyPatch, devices: None, remote: bool
) -> None:
    """Over --remote only the licence device follows; ctx.obj.cdm stays the device of the remote session."""
    monkeypatch.setattr(dl_config, "cdm", {"EXAMPLE": {"tv": "pr_tv"}})
    cmd = follower("tv", remote)
    assert cmd.cdm == "pr_tv"

    cmd.title_source.cdm_client = "web"
    cmd.follow_cdm_client()

    assert cmd.cdm is None
    assert cmd.title_source.ctx.obj.cdm == ("start" if remote else None)


def test_the_run_gives_the_service_the_client_kinds_without_profile_names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dl_config, "cdm", {"EXAMPLE": {"tv": "pr_tv", "Alice": "wv_alice", "default": "wv_def"}})
    monkeypatch.setattr(dl_config, "credentials", {"example": {"alice": "user:pass"}})
    cmd = dl.__new__(dl)
    cmd.service, cmd.cdm_override = "EXAMPLE", None
    assert cmd.run_cdm_clients() == ("tv",)

    cmd.cdm_override = "wv_other"
    assert cmd.run_cdm_clients() == ()


def test_a_client_kind_that_is_not_text_keys_no_device() -> None:
    assert choose_cdm({"EXAMPLE": BY_CLIENT}, "EXAMPLE", client=SimpleNamespace(), view="licence").device == "wv_def"  # type: ignore[arg-type]


def loaded(tmp_path: Path, text: str) -> Config:
    """The config that ``unshackle.yaml`` with ``text`` loads."""
    path = tmp_path / "unshackle.yaml"
    path.write_text(text, encoding="utf8")
    return Config.from_yaml(path)


@pytest.mark.parametrize("key", ["1080", '"1080"'], ids=["bare", "quoted"])
def test_a_bare_number_key_is_the_quoted_quality_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, devices: None, key: str
) -> None:
    cdm = loaded(tmp_path, f"cdm:\n  EXAMPLE:\n    {key}: pr_1080\n    web: wv_web\n    default: wv_def\n").cdm
    monkeypatch.setattr(dl_config, "cdm", cdm)
    cmd = dl.__new__(dl)
    cmd.vaults, cmd.log, cmd.cdm_override, cmd.title_source = None, logging.getLogger("test"), None, None

    assert choose_cdm(cdm, "EXAMPLE").device == "wv_def"
    assert quality_key(cdm["EXAMPLE"], 1080) == "1080"
    assert service_clients(cdm, "EXAMPLE", {}) == ("web",)
    assert cmd.get_cdm("EXAMPLE", quality=1080) == "pr_1080"
    assert cmd.get_cdm("EXAMPLE", quality=720) == "wv_def"
    assert KeyPolicy({}, quality=1080).cdm_config().cdm["EXAMPLE"] == "pr_1080"


def test_every_cdm_map_of_the_config_file_reads_a_number_key_as_text(tmp_path: Path) -> None:
    """The service override, the remote server entry and an API key entry, beside the top-level map."""
    entry = "{EXAMPLE: {1080: pr_1080}}"
    config = loaded(
        tmp_path,
        f"cdm: {entry}\nservices: {{EXAMPLE: {{cdm: {entry}}}}}\n"
        f"remote_services: {{srv: {{services: {{EXAMPLE: {{cdm: {entry}}}}}}}}}\n"
        f"serve: {{users: {{k: {{cdm: {entry}}}}}}}\n",
    )
    text = {"EXAMPLE": {"1080": "pr_1080"}}

    assert config.cdm == config.services["EXAMPLE"]["cdm"] == text
    assert config.remote_services["srv"]["services"]["EXAMPLE"]["cdm"] == text
    assert config.serve["users"]["k"]["cdm"] == text
    assert str(KeyPolicy.of("k", config.serve).entry_error("k")).startswith("k.cdm.EXAMPLE must be a device name")


@pytest.mark.parametrize(
    ("kind", "warning"),
    [
        ("1080", "EXAMPLE reports CDM client 1080, which is a quality key in a cdm entry, not a client kind"),
        ("box", "EXAMPLE reports CDM client box, which its cdm entry does not list as a client kind"),
        ("Web", None),
    ],
)
def test_a_kind_the_entry_cannot_have_is_logged_once_per_service(
    caplog: pytest.LogCaptureFixture, kind: str, warning: str | None
) -> None:
    buffer = SessionLogBuffer()
    service = SimpleNamespace(
        cdm_client=kind, cdm_clients=("web",), log=SessionLogMirror(logging.getLogger("EXAMPLE"), buffer)
    )

    with caplog.at_level(logging.WARNING):
        answers = {reported_client(service), reported_client(service)}

    assert answers == ({"web"} if warning is None else {None})
    assert [r.getMessage() for r in caplog.records] == ([warning] if warning else [])
    assert [r["message"] for r in buffer.since(0)] == ([warning] if warning else [])


def test_a_service_with_no_client_kinds_logs_only_a_quality_key(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        for kind in ("tv", ">=720"):
            reported_client(SimpleNamespace(cdm_client=kind, cdm_clients=(), log=logging.getLogger("EXAMPLE")))

    assert [r.getMessage() for r in caplog.records] == [
        "EXAMPLE reports CDM client >=720, which is a quality key in a cdm entry, not a client kind"
    ]
