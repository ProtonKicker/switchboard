"""Reasoning/thinking traces from agent CLIs must never reach clients."""

from __future__ import annotations

import pytest

from switchboard.exec_upstream import _clean


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("<thinking>plan the answer</thinking>hello", "hello"),
        ("<THINKING>a</THINKING>\n<reasoning>b</reasoning>done", "done"),
        ("pre<thought>hmm\nlines</thought>post", "prepost"),
        ("a <analysis>x</analysis> b", "a  b"),
        ("<thinking/>kept", "kept"),
        ("<reasoning source='cli' />done", "done"),
        ("no tags at all", "no tags at all"),
        ("<thinking>unclosed", ""),
        ("<think>plan</think>answer", "answer"),
        ("[thinking]\npreamble\n[/thinking]answer", "answer"),
    ],
)
def test_clean_strips_thinking_blocks(raw: str, expected: str) -> None:
    assert _clean(raw) == expected
