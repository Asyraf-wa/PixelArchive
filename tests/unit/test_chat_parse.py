import json

import pytest

from pixelarchive.config import Settings
from pixelarchive.services import chat


def _tool(args: dict[str, object]) -> dict[str, object]:
    call = {"function": {"name": chat.TOOL, "arguments": json.dumps(args)}}
    return {"choices": [{"message": {"content": None, "tool_calls": [call]}}]}


def test_arguments_from_a_tool_call() -> None:
    assert chat._arguments(_tool({"query": "pantai"}), "q") == {"query": "pantai"}


def test_arguments_from_json_in_text() -> None:
    text = 'Sure: {"query": "kenduri", "explanation": "Kenduri"}'
    data = {"choices": [{"message": {"content": text}}]}
    assert chat._arguments(data, "q")["query"] == "kenduri"


def test_plain_text_answer_falls_back_to_the_question() -> None:
    data = {"choices": [{"message": {"content": "I cannot help."}}]}
    assert chat._arguments(data, "kucing hitam") == {
        "query": "kucing hitam",
        "explanation": "I cannot help.",
    }


@pytest.mark.parametrize(
    ("url", "out"),
    [
        ("https://api.deepseek.com", True),
        ("http://localhost:11434/v1", False),
        ("http://host.docker.internal:1234/v1", False),
        ("http://192.168.1.20:11434/v1", False),
        ("http://127.0.0.1:8080/v1", False),
        ("http://8.8.8.8/v1", True),
    ],
)
def test_sends_out(url: str, out: bool) -> None:
    s = Settings(chat={"enabled": True, "base_url": url})  # type: ignore[arg-type]
    assert chat.sends_out(s) is out


def test_history_keeps_only_good_turns() -> None:
    raw = json.dumps(
        [
            {"question": "pantai", "arguments": {"query": "pantai", "evil": "x"}},
            {"question": "", "arguments": {}},
            "junk",
            {"question": "tahun lepas", "arguments": "not a dict"},
        ]
    )
    turns = chat.parse_history(raw)
    assert turns == [chat.Turn("pantai", {"query": "pantai"})]
    assert chat.parse_history("{not json") == []
    assert chat.parse_history(chat.dump_history(turns)) == turns
