"""The examples in the docs run, and the guide names everything there is."""

from __future__ import annotations

import inspect
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fancy_chat import DEFAULT_CONFIG, Chat, ChatApp, Store
from fancy_chat.asgi import _ROUTES
from support import sync

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "src" / "fancy_chat"
GUIDE = (ROOT / "AGENTS.md").read_text(encoding="utf-8")


def python_blocks(name: str) -> list[str]:
    return re.findall(r"```python\n(.*?)```", (ROOT / name).read_text(encoding="utf-8"), re.DOTALL)


def test_the_readme_example_prints_what_it_says(capsys: pytest.CaptureFixture[str]) -> None:
    [block] = python_blocks("README.md")
    exec(compile(block, "README.md", "exec"), {})
    assert capsys.readouterr().out.split() == re.findall(r"print\(.*  # (\S+)", block)


@sync
async def test_the_agents_example_builds_an_app(tmp_path: Path) -> None:
    [block] = python_blocks("AGENTS.md")
    names: dict[str, Any] = {}
    exec(compile(block, "AGENTS.md", "exec"), names)
    policy = SimpleNamespace(who=lambda *_: None, may=lambda *_: True, may_attach=lambda *_: True)
    app = names["build"](tmp_path / "chat.sqlite", object(), policy, object())
    assert isinstance(app, ChatApp)
    await app.chat.aclose()


def test_the_guide_names_every_setting() -> None:
    rows = {row[0]: row[1] for row in re.findall(r"^\| `(\w+)` \| (.*) \|$", GUIDE, re.MULTILINE)}
    for group, settings in DEFAULT_CONFIG.items():
        assert [name for name in settings if f"`{name}`" not in rows[group]] == [], group


def test_the_guide_names_every_argument_and_route() -> None:
    arguments = [name for name in inspect.signature(Chat).parameters if f"\n| `{name}` |" not in GUIDE]
    assert arguments == []
    for method, shape, handler in _ROUTES:
        path = "/".join("{}" if segment == "*" else segment for segment in shape)
        line = next(
            line for line in GUIDE.splitlines() if re.sub(r"\{\w+\}", "{}", line).startswith(f"| `{method} /{path}")
        )
        if handler in ("stream", "poll"):
            continue
        assert f"`{handler}`" in line
    methods = [name for name in vars(Store) if not name.startswith("_") and f"`{name}`" not in GUIDE]
    assert methods == []


def test_the_guide_names_every_error_with_its_status() -> None:
    codes = {int(status): line for status, line in re.findall(r"^\| (\d{3}) \| (.*) \|$", GUIDE, re.MULTILINE)}
    raised = {
        (code, int(status))
        for path in SOURCE.glob("*.py")
        for code, status in re.findall(r'ChatError\("([^"]+)", (\d+)\)', path.read_text(encoding="utf-8"))
    }
    assert len(raised) > 35
    missing = [
        (code, status)
        for code, status in sorted(raised)
        if f"`{code}`" not in codes[status] and f"`{code.partition('.')[0]}.*`" not in codes[status]
    ]
    assert missing == []
