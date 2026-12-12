"""Characterisation table: the device and DRM system each CDM ladder gives for one ``cdm`` config entry.

Device names start with the system they are for: ``wv_`` is Widevine, ``pr_`` is PlayReady. A stub is ``stub:wv`` or
``stub:pr``. Each answer tuple runs over the named systems of its column.
"""

import logging
from collections.abc import Callable
from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest

import unshackle.core.cdm as cdm_mod
from unshackle.commands.dl import dl
from unshackle.core.api import handlers, server_keys
from unshackle.core.api.key_policy import KeyPolicy
from unshackle.core.cdm.choice import choose_cdm
from unshackle.core.cdm.detect import is_playready_cdm

pytestmark = pytest.mark.unit

LOCAL = (None, "widevine", "playready", "pr")
SERVER = ("widevine", "playready", "wv")
LOADED = (None, "widevine", "playready")
TIER = {"devices": ["wv_tier"], "playready_devices": ["pr_tier"]}
DUAL = {"widevine": "wv_dev", "playready": "pr_dev"}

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
    # drift, not changed: a config key that is not a string crashes every ladder
    "quality key read as a number": ({"EXAMPLE": {1080: "wv_dev", "default": "pr_dev"}}, None, None),
    "missing entry": ({"OTHER": "pr_other"}, None, None),
    "per-key view replaces the entry": ({"EXAMPLE": DUAL, "OTHER": "wv_other"}, None, {"EXAMPLE": "pr_key"}),
    "per-key view, other service": ({"EXAMPLE": "wv_dev", "OTHER": "wv_other"}, None, {"OTHER": "pr_key"}),
    "per-key view, dual": ({"EXAMPLE": "wv_dev"}, None, {"EXAMPLE": DUAL}),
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
    if value is None or isinstance(value, (str, bool, list)):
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


def answers(monkeypatch: pytest.MonkeyPatch, cdm: dict, profile: str | None, key_cdm: dict | None) -> dict:
    """What every ladder answers for one config row.

    ``carried`` and ``reply`` order the systems for a track that carries PlayReady: per client system, and for
    the tracks reply per loaded device system, None being a session the server CDM does not license.
    """
    monkeypatch.setattr(handlers.config, "cdm", cdm, raising=False)
    user = {**TIER, **({"cdm": key_cdm} if key_cdm else {})}
    policy = KeyPolicy(user)
    view = policy.cdm_config()
    cmd = dl.__new__(dl)
    cmd.vaults = None
    track = SimpleNamespace(drm_preference=None)
    playready_track = SimpleNamespace(drm=[type("PlayReady", (), {})()])
    return {
        "dl": each(LOCAL, lambda s: cmd.get_cdm("EXAMPLE", profile, drm=s)),
        "load": each(LOCAL, lambda s: handlers.load_full_cdm("EXAMPLE", profile, s, view)),
        "stub": each(LOCAL, lambda s: handlers.resolve_server_cdm("EXAMPLE", profile, s, view)),
        "device": each(SERVER, lambda s: server_keys.resolve_device_name(policy, s, "EXAMPLE")),
        "settled": attempt(lambda: server_keys.detect_cdm_type_for_service("EXAMPLE", view)),
        "both": attempt(lambda: choose_cdm(view.cdm, "EXAMPLE").both),
        "candidates": each(SERVER, lambda s: server_keys.server_drm_candidates("EXAMPLE", policy, s, [track])),
        "carried": each(SERVER, lambda s: server_keys.server_drm_candidates("EXAMPLE", policy, s, [playready_track])),
        "reply": each(LOADED, lambda s: server_keys.server_drm_candidates("EXAMPLE", policy, "", [playready_track], s)),
    }


EXPECTED: dict[str, dict[str, Any]] = {
    "string widevine": {
        "dl": ("wv_dev", "wv_dev", "wv_dev", "wv_dev"),
        "load": ("wv_dev", "wv_dev", "stub:pr", "stub:pr"),
        "stub": ("stub:wv", "stub:wv", "stub:wv", "stub:wv"),
        "device": ("wv_dev", "wv_dev", "wv_dev"),
        "settled": "widevine",
        "both": False,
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
        "candidates": (["widevine", "playready"], ["playready", "widevine"], ["widevine", "playready"]),
        "carried": (["playready", "widevine"], ["playready", "widevine"], ["playready", "widevine"]),
        "reply": (["playready", "widevine"], ["playready", "widevine"], ["playready", "widevine"]),
    },
    "quality key read as a number": {
        "dl": ("AttributeError", "AttributeError", "AttributeError", "AttributeError"),
        "load": ("AttributeError", "AttributeError", "AttributeError", "AttributeError"),
        "stub": ("AttributeError", "AttributeError", "AttributeError", "AttributeError"),
        "device": ("AttributeError", "AttributeError", "AttributeError"),
        "settled": "AttributeError",
        "both": "AttributeError",
        "candidates": ("AttributeError", "AttributeError", "AttributeError"),
        "carried": ("AttributeError", "AttributeError", "AttributeError"),
        "reply": ("AttributeError", "AttributeError", "AttributeError"),
    },
    "missing entry": {
        "dl": (None, None, None, None),
        "load": (None, "stub:wv", "stub:pr", "stub:wv"),
        "stub": (None, "stub:wv", "stub:pr", "stub:wv"),
        "device": ("wv_tier", "pr_tier", "wv_tier"),
        "settled": None,
        "both": False,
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
        "candidates": (["widevine", "playready"], ["playready", "widevine"], ["widevine", "playready"]),
        "carried": (["widevine", "playready"], ["playready", "widevine"], ["playready", "widevine"]),
        "reply": (["playready", "widevine"], ["widevine", "playready"], ["playready", "widevine"]),
    },
}


@pytest.mark.parametrize("name", ROWS)
def test_each_ladder_gives_the_pinned_choice(monkeypatch: pytest.MonkeyPatch, devices: None, name: str) -> None:
    cdm, profile, key_cdm = ROWS[name]
    assert answers(monkeypatch, cdm, profile, key_cdm) == EXPECTED[name]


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
