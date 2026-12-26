"""What is installed is what the source says it is."""

from __future__ import annotations

from importlib.metadata import requires, version

import fancy_chat


def test_the_version_is_the_installed_one() -> None:
    assert fancy_chat.__version__ == version("fancy-chat-core")


def test_nothing_is_needed_to_run_it() -> None:
    assert (requires("fancy-chat-core") or []) == []
