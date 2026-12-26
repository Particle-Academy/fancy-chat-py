"""Settings, checked when the chat is built.

A key or a value nobody knows raises. The quiet reading of a typo in a limit is no limit.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

from .wire import is_int

DEFAULT_CONFIG: dict[str, dict[str, Any]] = {
    "agent": {"id": "agent"},
    "retention": {"events": 10000},
    "poll": {"wait_ms": 25000, "max_wait_ms": 30000, "interval_ms": 250, "limit": 500, "page_bytes": 4194304},
    "sse": {
        "heartbeat_ms": 15000,
        "max_duration_ms": 55000,
        "interval_ms": 250,
        "retry_ms": 2000,
        "write_timeout_ms": 20000,
    },
    "limits": {
        "body_bytes": 1048576,
        "body_timeout_ms": 15000,
        "json_depth": 64,
        "event_bytes": 262144,
        "part_bytes": 65536,
        "part_depth": 3,
        "parts_per_message": 64,
        "streamed_chars": 1048576,
        "queue_length": 20,
        "requests_per_turn": 64,
        "tool_output_chars": 16384,
        "connections_per_actor": 32,
        "cached_threads": 256,
    },
    "attachments": {"max_bytes": 26214400, "name_chars": 255, "types": None},
    "turn": {"timeout_ms": 600000},
    "reaper": {"timeout_ms": 600000, "include_parked": False},
    "cancel": {"confirm_wait_ms": 2000},
    "typed_approval": {"enabled": False, "locale": "en", "phrases": {}},
    "suggestions": {
        "enabled": False,
        "modes": [],
        "max_count": 3,
        "max_chars": 80,
        "max_input_chars": 4000,
        "timeout_ms": 15000,
    },
    "undo": {"default_ms": 30000, "max_ms": 600000, "batch": 200},
    "edit_resend": {"policy": "branch"},
}

_CEILING = 2**53 - 1
# Where a number may be other than 1 or more: (least, most).
_RANGES = {
    "retention.events": (0, _CEILING),
    "poll.wait_ms": (0, _CEILING),
    "poll.max_wait_ms": (0, _CEILING),
    "limits.json_depth": (8, 200),
    "limits.queue_length": (0, _CEILING),
    "limits.tool_output_chars": (0, _CEILING),
    "reaper.timeout_ms": (0, _CEILING),
    "cancel.confirm_wait_ms": (0, _CEILING),
    "suggestions.max_input_chars": (0, _CEILING),
}


def _texts(value: object, name: str) -> None:
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) and item != "" for item in value):
        raise TypeError(f"chat config: `{name}` must be a list of text.")


def _phrases(value: object) -> None:
    if not isinstance(value, Mapping):
        raise TypeError("chat config: `typed_approval.phrases` must map a locale to its phrases.")
    for locale, lists in value.items():
        name = f"typed_approval.phrases.{locale}"
        if not isinstance(lists, Mapping) or not set(lists) <= {"approve", "reject"}:
            raise ValueError(f"chat config: `{name}` takes `approve` and `reject`.")
        for key, phrases in lists.items():
            _texts(phrases, f"{name}.{key}")


def _check(name: str, value: object, default: object) -> None:
    if name == "typed_approval.phrases":
        _phrases(value)
    elif name == "edit_resend.policy":
        if value not in ("branch", "truncate"):
            raise ValueError(f"chat config: `{name}` is {value!r}; it must be `branch` or `truncate`.")
    elif name == "attachments.types":
        if value is not None:
            _texts(value, name)
    elif isinstance(default, bool):
        if not isinstance(value, bool):
            raise TypeError(f"chat config: `{name}` must be True or False.")
    elif isinstance(default, int):
        least, most = _RANGES.get(name, (1, _CEILING))
        if not is_int(value):
            raise TypeError(f"chat config: `{name}` must be a whole number.")
        if not least <= value <= most:  # type: ignore[operator]
            raise ValueError(f"chat config: `{name}` is {value}; it must be from {least} to {most}.")
    elif isinstance(default, list):
        _texts(value, name)
    elif not isinstance(value, str) or value == "":
        raise TypeError(f"chat config: `{name}` must be text.")


def resolve_config(given: Mapping[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """The defaults with `given` over them. Raises on a key or value nobody knows."""
    config = copy.deepcopy(DEFAULT_CONFIG)
    for group, settings in (given or {}).items():
        if group not in config:
            raise ValueError(f"chat config: there is no `{group}`; it takes {', '.join(config)}.")
        if not isinstance(settings, Mapping):
            raise TypeError(f"chat config: `{group}` must hold named settings.")
        for key, value in settings.items():
            if key not in config[group]:
                raise ValueError(f"chat config: `{group}` has no `{key}`; it takes {', '.join(config[group])}.")
            _check(f"{group}.{key}", value, config[group][key])
            config[group][key] = copy.deepcopy(value)
    types = config["attachments"]["types"]
    if types is not None:
        config["attachments"]["types"] = [kind.lower() for kind in types]
    if config["undo"]["default_ms"] > config["undo"]["max_ms"]:
        raise ValueError("chat config: `undo.default_ms` is over `undo.max_ms`.")
    typed = config["typed_approval"]
    if typed["enabled"] and not typed["phrases"].get(typed["locale"]):
        raise ValueError("chat config: `typed_approval` is on and has no phrases for its locale.")
    return config
