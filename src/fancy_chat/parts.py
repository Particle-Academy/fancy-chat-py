"""Message parts: what a part may hold, and how one reads as plain text."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from .contract import EXTENSION, Origin, Part
from .wire import encode, is_int, is_number, json_bytes, optional_text

CORE_PART_KINDS = (
    "text",
    "code",
    "table",
    "chart",
    "file",
    "image",
    "tool-call",
    "tool-result",
    "card",
    "question",
    "approval",
)
CHART_TYPES = ("line", "bar", "area", "pie", "scatter")

_LINK = re.compile(r"https?://", re.IGNORECASE)
_MIME = re.compile(r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}")
_FENCE = "```"


@dataclass(frozen=True, slots=True)
class PartLimits:
    max_part_bytes: int = 65536
    #: Card nesting, the outermost part being 1.
    max_depth: int = 3
    max_parts: int = 64


DEFAULT_PART_LIMITS = PartLimits()


def _text(part: Part) -> str | None:
    good = (
        part.get("format") in ("markdown", "plain")
        and isinstance(part.get("text"), str)
        and ("interim" not in part or isinstance(part["interim"], bool))
    )
    return None if good else "part.text"


def _code(part: Part) -> str | None:
    good = isinstance(part.get("language"), str) and isinstance(part.get("code"), str)
    return None if good and optional_text(part.get("filename")) else "part.code"


def _table(part: Part) -> str | None:
    columns, rows = part.get("columns"), part.get("rows")
    if not isinstance(columns, list) or not isinstance(rows, list) or not optional_text(part.get("caption")):
        return "part.table"
    for column in columns:
        if (
            not isinstance(column, dict)
            or not isinstance(column.get("key"), str)
            or column["key"] == ""
            or not isinstance(column.get("label"), str)
            or not optional_text(column.get("type"))
        ):
            return "part.table"
    return None if all(isinstance(row, dict) for row in rows) else "part.table"


def _chart(part: Part, origin: Origin) -> str | None:
    if not optional_text(part.get("title")):
        return "part.chart"
    if "echarts" in part:
        # Raw options run formatter strings: from trusted server code only, never a model.
        if origin != "server":
            return "part.chart.raw"
        return None if isinstance(part["echarts"], dict) else "part.chart"
    spec = part.get("spec")
    if not isinstance(spec, dict) or spec.get("type") not in CHART_TYPES or not isinstance(spec.get("series"), list):
        return "part.chart"
    for series in spec["series"]:
        if (
            not isinstance(series, dict)
            or not isinstance(series.get("data"), list)
            or not optional_text(series.get("name"))
        ):
            return "part.chart"
    return None


def _file(part: Part) -> str | None:
    good = (
        all(isinstance(part.get(key), str) for key in ("name", "mimeType", "ref"))
        and is_int(part.get("size"))
        and part["size"] >= 0
    )
    return None if good else "part.file"


def _image(part: Part) -> str | None:
    good = isinstance(part.get("ref"), str) and isinstance(part.get("alt"), str)
    sized = all(part.get(key) is None or is_number(part[key]) for key in ("width", "height"))
    return None if good and sized else "part.image"


def _tool_call(part: Part) -> str | None:
    good = isinstance(part.get("toolCallId"), str) and isinstance(part.get("name"), str)
    return None if good and isinstance(part.get("args"), dict) else "part.tool-call"


def _tool_result(part: Part) -> str | None:
    good = (
        isinstance(part.get("toolCallId"), str)
        and part.get("outcome") in ("ok", "failure", "refusal")
        and isinstance(part.get("content"), (str, list))
        and (part.get("durationMs") is None or is_number(part["durationMs"]))
    )
    return None if good else "part.tool-result"


def _card(part: Part, origin: Origin, limits: PartLimits, depth: int) -> str | None:
    if not isinstance(part.get("cardType"), str) or not optional_text(part.get("title")):
        return "part.card"
    if not isinstance(part.get("body"), list):
        return "part.card"
    if "fields" in part:
        fields = part["fields"]
        if not isinstance(fields, list) or not all(
            isinstance(f, dict) and isinstance(f.get("label"), str) and isinstance(f.get("value"), str) for f in fields
        ):
            return "part.card"
    if "actions" in part:
        if not isinstance(part["actions"], list):
            return "part.card.action"
        for action in part["actions"]:
            if (
                not isinstance(action, dict)
                or not isinstance(action.get("id"), str)
                or not isinstance(action.get("label"), str)
            ):
                return "part.card.action"
            link = action.get("kind") == "link"
            if link and not (isinstance(action.get("href"), str) and _LINK.match(action["href"])):
                return "part.card.action"
            if not link and action.get("kind") != "post-back":
                return "part.card.action"
    for child in part["body"]:
        if error := _check(child, origin, limits, depth + 1):
            return error
    return None


def _check(part: object, origin: Origin, limits: PartLimits, depth: int) -> str | None:
    if depth > limits.max_depth:
        return "part.depth"
    if not isinstance(part, dict):
        return "part.shape"
    if not isinstance(part.get("id"), str) or part["id"] == "":
        return "part.id"
    if depth == 1 and json_bytes(part) > limits.max_part_bytes:
        return "part.size"
    match part.get("kind"):
        case "text":
            return _text(part)
        case "code":
            return _code(part)
        case "table":
            return _table(part)
        case "chart":
            return _chart(part, origin)
        case "file":
            return _file(part)
        case "image":
            return _image(part)
        case "tool-call":
            return _tool_call(part)
        case "tool-result":
            return _tool_result(part)
        case "card":
            return _card(part, origin, limits, depth)
        case "question" | "approval" as kind:
            # A reference to a server record: a model can never place one.
            if origin != "server":
                return "part.hitl.origin"
            ref = part.get(f"{kind}Id")
            return None if isinstance(ref, str) and ref != "" else f"part.{kind}"
        case str() as kind if EXTENSION.fullmatch(kind):
            return None
    return "part.kind"


def validate_part(part: object, origin: Origin, limits: PartLimits = DEFAULT_PART_LIMITS) -> str | None:
    """None when the part is good, else its error code. App kinds are named `x-<app>.<name>`."""
    try:
        return _check(part, origin, limits, 1)
    except ValueError:
        # Not JSON (a non-finite number, half a surrogate pair): it could never be sent.
        return "part.shape"


def validate_parts(parts: object, origin: Origin, limits: PartLimits = DEFAULT_PART_LIMITS) -> str | None:
    if not isinstance(parts, list):
        return "message.parts"
    if len(parts) > limits.max_parts:
        return "message.parts.count"
    for part in parts:
        if error := validate_part(part, origin, limits):
            return error
    return None


def attachments_in(parts: list[Part]) -> Iterator[Part]:
    """Every `file` and `image` part, those inside cards included."""
    for part in parts:
        if part["kind"] in ("file", "image"):
            yield part
        elif part["kind"] == "card":
            yield from attachments_in(part["body"])


def check_attachment(part: Part, *, max_bytes: int, types: list[str] | None, name_chars: int) -> str | None:
    """What a person may attach: a ref, and for a file a name that is only a name, a size and type.

    The size and the type are what the client says they are. Check the stored file itself in
    the host's own `attachment` hook.
    """
    ref = part["ref"]
    if ref == "" or _hidden(ref):
        return f"part.{part['kind']}"
    if part["kind"] == "image":
        return None
    name, mime = part["name"], part["mimeType"]
    if name.strip(" .") == "" or len(name) > name_chars or "/" in name or "\\" in name or _hidden(name):
        return "attachment.name"
    if mime != "" and not _MIME.fullmatch(mime):
        return "attachment.type"
    if types is not None and mime.lower() not in types:
        return "attachment.type"
    return "attachment.size" if part["size"] > max_bytes else None


def _hidden(text: str) -> bool:
    """Control and format characters: line breaks, NUL, and the marks that reverse a file name."""
    return any(unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp") for char in text)


def _cell(value: Any) -> str:
    if value is None:
        text = ""
    elif isinstance(value, str):
        text = value
    else:
        text = encode(value)
    return re.sub(r"[\t\n\r]", " ", text)


def part_to_text(part: Part) -> str:
    """Plain text for a part, for copying, notifications and kinds nobody can render."""
    kind = part.get("kind")
    match kind:
        case "text":
            return str(part.get("text") or "")
        case "code":
            return f"{_FENCE}{part.get('language') or ''}\n{part.get('code') or ''}\n{_FENCE}"
        case "table":
            columns = part.get("columns") or []
            lines = ["\t".join(_cell(column["label"]) for column in columns)]
            lines += ["\t".join(_cell(row.get(c["key"])) for c in columns) for row in part.get("rows") or []]
            return "\n".join(lines)
        case "chart":
            return f"[chart: {part['title']}]" if part.get("title") else "[chart]"
        case "file":
            return f"[file: {part.get('name') or ''}]"
        case "image":
            return f"[image: {part.get('alt') or ''}]"
        case "tool-call":
            return f"[tool: {part.get('name') or ''}]"
        case "tool-result":
            content = part.get("content")
            return content if isinstance(content, str) else f"[tool result: {part.get('outcome') or ''}]"
        case "card":
            texts = [part.get("title") or "", *(part_to_text(child) for child in part.get("body") or [])]
            return "\n".join(text for text in texts if text != "")
    return f"[{kind}]"
