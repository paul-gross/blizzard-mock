"""The Claude Code session file: where it lives and the JSONL records it holds.

Shared the way :mod:`blizzard_mock.harness_identity` is: the mock harness appends records as it runs and ``mock_data``
writes a fixture's whole transcript, neither importing the other. The caller supplies every time and tool id.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

#: The subdirectory every session file is grouped under; the reader globs ``<root>/*/<session_id>.jsonl``.
PROJECT_DIR_NAME = "mock-claude-code"


def session_path(root: Path, session_id: str) -> Path:
    return root / PROJECT_DIR_NAME / f"{session_id}.jsonl"


def record_line(
    record_type: str,
    message: Mapping[str, object],
    *,
    session_id: str,
    cwd: str,
    at: datetime,
    extra: Mapping[str, object] | None = None,
) -> str:
    """One record as its line of the file; ``extra`` merges onto the record after the ordinary fields."""
    record = {
        "type": record_type,
        "sessionId": session_id,
        "cwd": cwd,
        "timestamp": at.isoformat(),
        "message": dict(message),
        **(extra or {}),
    }
    return json.dumps(record) + "\n"


def text_block(text: str) -> dict[str, object]:
    return {"type": "text", "text": text}


def tool_use_block(tool_use_id: str, name: str, tool_input: Mapping[str, object]) -> dict[str, object]:
    return {"type": "tool_use", "id": tool_use_id, "name": name, "input": dict(tool_input)}


def tool_result_block(tool_use_id: str, output: str) -> dict[str, object]:
    return {"type": "tool_result", "tool_use_id": tool_use_id, "content": output}


def user_message(content: str | list[dict[str, object]]) -> dict[str, object]:
    return {"role": "user", "content": content}


def assistant_message(
    content: list[dict[str, object]], *, model: str, usage: Mapping[str, object] | None = None
) -> dict[str, object]:
    spent = {} if usage is None else {"usage": dict(usage)}
    return {"role": "assistant", "model": model, **spent, "content": content}
