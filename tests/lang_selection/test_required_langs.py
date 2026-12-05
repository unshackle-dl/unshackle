from __future__ import annotations

import pytest

from unshackle.commands.dl import dl
from unshackle.core.utilities import missing_required_langs


@pytest.mark.parametrize(
    "required,available,expected",
    [
        # -l en,fr with --require-audio en: fr may be absent, en may not
        (["en"], ["en", "de"], []),
        (["en"], ["fr", "de"], ["en"]),
        (["en", "fr"], ["en"], ["fr"]),
        (["en", "fr"], [], ["en", "fr"]),
        ([], ["de"], []),
        # regional and script variants satisfy the base tag
        (["en"], ["en-US"], []),
        (["es"], ["es-419"], []),
        (["zh"], ["zh-Hans"], []),
        # tracks with no language tag satisfy nothing
        (["en"], [None], ["en"]),
        # a bare exclusion asks for absence, so nothing is required
        (["-fr"], ["en"], []),
    ],
)
def test_missing_required_langs(required, available, expected):
    assert missing_required_langs(required, available) == expected


def test_orig_resolves_to_the_title_language():
    assert missing_required_langs(["orig"], ["ja"], "ja") == []
    assert missing_required_langs(["orig"], ["en"], "ja") == ["ja"]
    # an unresolvable 'orig' requires nothing rather than failing every title
    assert missing_required_langs(["orig"], ["en"], None) == []


def test_a_regional_tag_never_matches_another_region():
    assert missing_required_langs(["en-US"], ["en-US"], exact=True) == []
    assert missing_required_langs(["en-US"], ["en-GB"], exact=True) == ["en-US"]
    assert missing_required_langs(["en-US"], ["en-GB"]) == ["en-US"]
    # 'orig' is the service's tag, so its region does not narrow the match
    assert missing_required_langs(["orig"], ["en-GB"], "en-US") == []


def test_all_and_best_tokens_require_nothing():
    # they mean "whatever exists", so they can never be missing
    assert missing_required_langs(["all"], []) == []
    assert missing_required_langs(["best"], []) == []


@pytest.mark.parametrize("flag", ["--require-audio", "--require-video"])
def test_require_flags_parse_a_comma_list(flag):
    param = next(p for p in dl.cli.params if flag in p.opts)
    assert param.default == []
    assert param.type.convert("en,ja", param, None) == ["en", "ja"]


def test_api_accepts_the_require_flags():
    from tests.admission import refusal

    # unlike require_subs, these carry no conflict with a language selection
    assert (
        refusal(
            {"service": "EXAMPLE", "title": "x", "require_audio": ["en"], "require_video": ["en"], "lang": ["en", "fr"]}
        )
        is None
    )


@pytest.mark.parametrize(
    "value",
    ["en,fr", "en", {"lang": "en"}, [1], ["en", None]],
)
@pytest.mark.parametrize("key", ["require_audio", "require_video"])
def test_api_rejects_a_non_array_require_value(key, value):
    # a JSON string iterates character by character and blows up in langcodes, so it must 400 first
    from tests.admission import refusal

    error = refusal({"service": "EXAMPLE", "title": "x", key: value})
    assert error == f"{key} must be an array of language strings"


def test_require_subs_no_longer_conflicts_with_s_lang():
    # gate and selection are separate concerns: -sl decides what to keep, --require-subs only gates
    from tests.admission import refusal

    assert refusal({"service": "EXAMPLE", "title": "x", "s_lang": ["en", "ko", "ja"], "require_subs": ["en"]}) is None


def test_exact_lang_turns_off_the_bare_tag_fallback():
    assert missing_required_langs(["en"], ["en-GB"]) == []
    assert missing_required_langs(["en"], ["en-GB"], exact=True) == ["en"]
