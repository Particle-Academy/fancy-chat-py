"""Settings nobody knows, or that would switch a limit off, raise."""

from __future__ import annotations

import re
from typing import Any

import pytest

from fancy_chat import DEFAULT_CONFIG, Chat, ChatApp, resolve_config

NUMBERS = [
    (group, key)
    for group, settings in DEFAULT_CONFIG.items()
    for key, value in settings.items()
    if isinstance(value, int) and not isinstance(value, bool)
]


def test_the_defaults_are_good_and_nobody_shares_them() -> None:
    config = resolve_config()
    assert config == DEFAULT_CONFIG
    config["limits"]["event_bytes"] = 1
    config["suggestions"]["modes"].append("x")
    assert resolve_config() == DEFAULT_CONFIG != config


@pytest.mark.parametrize(("group", "key"), NUMBERS)
def test_a_number_must_be_one(group: str, key: str) -> None:
    for bad in (None, "10", 1.5, True, float("inf")):
        with pytest.raises(TypeError, match=re.escape(f"`{group}.{key}`")):
            resolve_config({group: {key: bad}})
    for bad in (-1, 2**53):
        with pytest.raises(ValueError, match=re.escape(f"`{group}.{key}`")):
            resolve_config({group: {key: bad}})


@pytest.mark.parametrize(
    "name",
    [
        "event_bytes",
        "part_bytes",
        "part_depth",
        "parts_per_message",
        "body_bytes",
        "streamed_chars",
        "connections_per_actor",
    ],
)
def test_a_limit_is_never_zero(name: str) -> None:
    with pytest.raises(ValueError, match="must be from 1"):
        resolve_config({"limits": {name: 0}})


@pytest.mark.parametrize(
    "bad",
    [
        {"limit": {}},
        {"limits": {"event_byte": 1}},
        {"limits": 5},
        {"limits": None},
        {"limits": {"json_depth": 201}},
        {"limits": {"json_depth": 7}},
        {"edit_resend": {"policy": "delete"}},
        {"agent": {"id": ""}},
        {"agent": {"id": 5}},
        {"attachments": {"types": "image/png"}},
        {"attachments": {"types": [""]}},
        {"attachments": {"types": [5]}},
        {"suggestions": {"modes": "chat"}},
        {"suggestions": {"enabled": 1}},
        {"reaper": {"include_parked": "no"}},
        {"undo": {"default_ms": 700_000}},
        {"typed_approval": {"enabled": True}},
        {"typed_approval": {"enabled": True, "locale": "fr", "phrases": {"en": {"approve": ["ok"]}}}},
        {"typed_approval": {"phrases": ["approve"]}},
        {"typed_approval": {"phrases": {"en": {"approved": ["ok"]}}}},
        {"typed_approval": {"phrases": {"en": {"approve": "ok"}}}},
        {"typed_approval": {"phrases": {"en": ["approve"]}}},
    ],
)
def test_what_nobody_knows_raises(bad: Any) -> None:
    with pytest.raises((TypeError, ValueError), match=r"^chat config: "):
        Chat(config=bad)


def test_types_are_compared_in_lower_case() -> None:
    assert resolve_config({"attachments": {"types": ["Image/PNG"]}})["attachments"]["types"] == ["image/png"]


def test_a_hook_that_is_not_one_raises() -> None:
    hook: Any = True
    with pytest.raises(TypeError, match="`access` must be a function"):
        Chat(access=hook)


def test_a_prefix_or_upkeep_that_cannot_work_raises() -> None:
    for prefix in ("chat", "/chat/", "/"):
        with pytest.raises(ValueError, match="prefix"):
            ChatApp(Chat(), prefix=prefix)
    with pytest.raises(ValueError, match="maintain_ms"):
        ChatApp(Chat(), maintain_ms=0)
