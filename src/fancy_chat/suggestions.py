"""Quick replies: short plain-text next messages offered under the agent's settled reply.

They are model output shown to a person, so they are held to one clean line each. A pick is
only ever an ordinary human message.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

from .contract import normalize_phrase


def _clean(text: str) -> str:
    out = []
    for char in text:
        category = unicodedata.category(char)
        if category == "Cf":
            continue
        out.append(" " if category == "Cc" or category[0] == "Z" else char)
    return re.sub(" +", " ", "".join(out)).strip(" ")


def is_suggestion_text(text: object) -> bool:
    """One clean line: not empty, no control or format characters, no padding."""
    return (
        isinstance(text, str)
        and text != ""
        and text == text.strip(" ")
        and not any(unicodedata.category(char) in ("Cc", "Cf") for char in text)
    )


def sanitize_suggestions(
    raw: object, *, max_count: int = 3, max_chars: int = 80, refuse: Iterable[str] = ()
) -> list[dict[str, str]]:
    """What a server runs on the model's output before it appends anything. Too long is dropped,
    never cut, and so is a phrase that would read as a typed approval.
    """
    refused = {normalize_phrase(phrase) for phrase in refuse}
    kept: list[str] = []
    for item in raw if isinstance(raw, list) else []:
        if len(kept) >= max_count:
            break
        text = _clean(item) if isinstance(item, str) else ""
        if text == "" or len(text) > max_chars or text in kept or normalize_phrase(text) in refused:
            continue
        kept.append(text)
    return [{"id": f"s{index}", "text": text} for index, text in enumerate(kept, 1)]


def check_suggestion_items(items: object) -> list[dict[str, str]] | None:
    """The items of a `suggestions.updated`, or None when any is not `{id, text}` with a fresh id
    and clean text.
    """
    if not isinstance(items, list):
        return None
    out: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or item["id"] == "":
            return None
        if any(kept["id"] == item["id"] for kept in out) or not is_suggestion_text(item.get("text")):
            return None
        out.append({"id": item["id"], "text": item["text"]})
    return out
