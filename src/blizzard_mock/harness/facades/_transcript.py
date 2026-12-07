"""Claude-Code-shaped JSONL transcript writer for the ``claude_code`` facade.

Implements :class:`~blizzard_mock.harness.engine.ITranscriptWriter`. Assistant records carry
``model``/``usage`` (epic #57), synthesized by :mod:`._usage`, not a real token count.
``TRANSCRIPTS_ROOT_ENV_VAR``/:func:`transcripts_root` are shared with ``opencode``'s own writer.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from blizzard_mock.claude_session import (
    assistant_message,
    record_line,
    session_path,
    text_block,
    tool_result_block,
    tool_use_block,
    user_message,
)
from blizzard_mock.harness.engine import ITranscriptWriter, RunResult
from blizzard_mock.harness.facades._text import render_ask_text
from blizzard_mock.harness.facades._usage import MOCK_MODEL, synthesize_usage_tokens

#: Env var also read by the real runner; writer and reader must agree on this
#: name. Never falls back to a real ``~/.claude/projects``.
TRANSCRIPTS_ROOT_ENV_VAR = "BZ_TRANSCRIPTS_ROOT"


def transcripts_root(env: Mapping[str, str], *, fence_dir: Path) -> Path:
    """Where transcript files are written for this run.

    Reads the explicit :data:`TRANSCRIPTS_ROOT_ENV_VAR` override; when unset,
    falls back to a path under the fence rather than any real home directory.
    """
    override = env.get(TRANSCRIPTS_ROOT_ENV_VAR)
    if override:
        return Path(override)
    return fence_dir / ".blizzard-mock-harness" / "transcripts"


class ClaudeTranscriptWriter:
    """Appends Claude-Code-shaped JSONL records for one session.

    Opened in append mode per record, so spawn and a later ``--resume`` accumulate.
    """

    def __init__(self, *, session_id: str, root: Path, cwd: Path) -> None:
        self._session_id = session_id
        self._cwd = cwd
        self._path = session_path(root, session_id)

    @property
    def path(self) -> Path:
        """The JSONL file this writer appends to."""
        return self._path

    def record_user(self, text: str) -> None:
        self._append("user", user_message(text))

    def record_result(self, result: RunResult) -> None:
        text = render_ask_text(result) if result.subtype == "ask" else result.text
        usage = synthesize_usage_tokens(text)
        self._append("assistant", assistant_message([text_block(text)], model=MOCK_MODEL, usage=usage))

    def record_tool_call(self, name: str, tool_input: Mapping[str, object]) -> str:
        tool_use_id = f"toolu_{uuid.uuid4().hex}"
        # A smaller mid-turn usage figure than the closing text turn (`_usage.py`'s
        # lower bases).
        usage = synthesize_usage_tokens(name, base_input=50, base_output=10)
        content = [tool_use_block(tool_use_id, name, tool_input)]
        self._append("assistant", assistant_message(content, model=MOCK_MODEL, usage=usage))
        return tool_use_id

    def record_tool_result(self, tool_use_id: str, output: str) -> None:
        self._append("user", user_message([tool_result_block(tool_use_id, output)]))

    def record_raw(self, record_type: str, message: dict[str, object], *, extra: Mapping[str, object]) -> None:
        """Append a record carrying top-level fields ``_append`` never sets — today, only
        the synthetic usage-limit shape's own ``isApiErrorMessage``/``error`` siblings of
        ``message`` (the verbatim 2026-09-05 shape). ``extra`` merges onto
        the record after the ordinary fields."""
        self._append(record_type, message, extra=extra)

    def _append(
        self, record_type: str, message: dict[str, object], *, extra: Mapping[str, object] | None = None
    ) -> None:
        line = record_line(
            record_type,
            message,
            session_id=self._session_id,
            cwd=str(self._cwd),
            at=datetime.now(UTC),
            extra=extra,
        )
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as f:
            f.write(line)


# Typecheck-time Protocol conformance sentinel, matching the pattern
# ``blizzard/exemplars/python/exemplar/hub/store/internal/permit_store.py`` documents.
def _conforms_transcript_writer(x: ClaudeTranscriptWriter) -> ITranscriptWriter:  # pyright: ignore[reportUnusedFunction]
    return x
