"""Mock Claude Code facade (``mock-claude-code``).

Presents Claude Code's non-interactive CLI/wire surface. Only the CLI shape
and output format live here; behavior, fence, and session state are the
shared :mod:`blizzard_mock.harness.engine`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import uuid
from collections.abc import Mapping
from pathlib import Path

from blizzard_mock.harness.engine import FenceError, RunResult, acquired_worktree, assert_fenced, fence_base_dir
from blizzard_mock.harness.facades import _common
from blizzard_mock.harness.facades._hooks import build_hook_runner
from blizzard_mock.harness.facades._text import render_ask_text
from blizzard_mock.harness.facades._transcript import ClaudeTranscriptWriter, transcripts_root
from blizzard_mock.harness.facades._usage import MOCK_MODEL, synthesize_cost_usd, synthesize_usage_tokens

_USAGE = """\
mock-claude-code — mock Claude Code coding-harness facade

Usage:
  mock-claude-code -p [--output-format text|json|stream-json [--verbose]] [--session-id <uuid>]
    [--settings <path>] [--permission-mode <mode>] [--permission-prompts <target>] "<script>"
  mock-claude-code -p --resume <session-id> [--settings <path>] "<resume-script>"

--output-format stream-json needs --verbose, as in the real CLI: one JSON event per
line, a system/init event first and the result envelope last.

--settings names a Claude Code settings document; its PostToolUse and SessionEnd
hook commands are executed as real subprocesses.

The prompt is the program: it is Python, exec()'d in the acquired worktree with
the helper surface bound: ask, apply_diff, commit, tool_call, verdict, hang,
crash, state, answer. Fenced — refuses to run unless test scaffolding marks the
environment.

See src/blizzard_mock/harness/README.md for the full contract.
"""

# The real shape, so the health probe's real normalizer gets exercised.
_MOCK_VERSION_NUMBER = "2.1.278"
_MOCK_VERSION = f"{_MOCK_VERSION_NUMBER} (Claude Code)"

_STREAM_JSON = "stream-json"


class ClaudeCodeWire:
    """Render a :class:`RunResult` as Claude Code's headless output.

    ``--output-format json`` -> the ``result`` envelope; ``stream-json`` -> a ``system/init``
    event before the script runs, then the assistant's message and the same ``result``
    envelope, one event per line; ``text`` -> the message.
    """

    def __init__(self, output_format: str = "text") -> None:
        self._format = output_format

    def render_identity(self, session_id: str, tools: list[str] | None = None) -> str | None:
        """A stream opens with its ``system/init`` event, naming the session and the
        version; ``json`` and ``text`` carry no preamble, their session id arriving only
        on ``render``'s own final record."""
        if self._format != _STREAM_JSON:
            return None
        init = {
            **({"tools": tools} if tools is not None else {}),
            "type": "system",
            "subtype": "init",
            "session_id": session_id,
            "model": MOCK_MODEL,
            "claude_code_version": _MOCK_VERSION_NUMBER,
        }
        return json.dumps(init) + "\n"

    def render(self, result: RunResult) -> str:
        text = render_ask_text(result) if result.subtype == "ask" else result.text
        if self._format not in ("json", _STREAM_JSON):
            return f"{text}\n"
        envelope = self._envelope(result, text)
        if self._format == "json" or not text:
            return json.dumps(envelope) + "\n"
        message = {
            "type": "assistant",
            "message": {"model": MOCK_MODEL, "role": "assistant", "content": [{"type": "text", "text": text}]},
            "parent_tool_use_id": None,
            "session_id": result.session_id,
        }
        return json.dumps(message) + "\n" + json.dumps(envelope) + "\n"

    @staticmethod
    def _envelope(result: RunResult, text: str) -> dict[str, object]:
        # Claude Code has no "ask" result subtype; a parked worker simply ends its
        # turn successfully, the ask riding the result text.
        subtype = "success" if result.subtype == "ask" else result.subtype
        # A realistic `usage` + `total_cost_usd` (blizzard epic #57): deterministic,
        # not tied to any real pricing (`_usage.py`).
        usage = synthesize_usage_tokens(text)
        envelope: dict[str, object] = {
            "type": "result",
            "subtype": subtype,
            "is_error": result.is_error,
            "result": text,
            "session_id": result.session_id,
            "num_turns": result.num_turns,
            "duration_ms": result.duration_ms,
            "model": MOCK_MODEL,
            "usage": usage,
            "total_cost_usd": synthesize_cost_usd(usage),
        }
        if subtype == "error_during_execution":
            # The real CLI's crash envelope (e.g. a SIGINT-interrupted turn) carries no
            # `result` key at all, only its cost and usage.
            del envelope["result"]
        return envelope


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mock-claude-code", add_help=True)
    parser.add_argument("prompt", nargs="?", default=None)
    parser.add_argument("-p", "--print", action="store_true", dest="print_mode")
    parser.add_argument("--output-format", choices=["text", "json", _STREAM_JSON], default="text")
    parser.add_argument("--verbose", action="store_true", help="required by --output-format stream-json")
    parser.add_argument("--session-id", default=None)
    parser.add_argument("--resume", default=None, metavar="SESSION_ID")
    parser.add_argument(
        "--settings",
        default=None,
        help="worker hook settings document; its PostToolUse/SessionEnd commands are executed",
    )
    # All three are RECORDED onto the session state and
    # otherwise ignored.
    parser.add_argument("--model", default=None, help="recorded onto the session, not acted on")
    parser.add_argument("--effort", default=None, help="recorded onto the session, not acted on")
    parser.add_argument("--autocompact", default=None, dest="compaction_window", help="recorded, not acted on")
    parser.add_argument("--permission-mode", default=None, help="accepted for runner CLI compatibility, not acted on")
    parser.add_argument(
        "--permission-prompts", default=None, help="accepted for runner CLI compatibility, not acted on"
    )
    # The operator bundle's companion files: accepted so a bundled runner's argv parses, recorded
    # nowhere and never loaded.
    parser.add_argument("--mcp-config", type=Path)
    parser.add_argument("--tools")
    parser.add_argument("--allowedTools", nargs="+", default=[])
    parser.add_argument("--strict-mcp-config", action="store_true")
    parser.add_argument("--setting-sources")
    parser.add_argument("--disable-slash-commands", action="store_true")
    parser.add_argument("--agents", default=None, help="accepted for runner CLI compatibility, not acted on")
    parser.add_argument("--plugin-dir", default=None, help="accepted for runner CLI compatibility, not acted on")
    return parser


def _build_transcript_writer(
    session_id: str | None, *, cwd: Path, env: Mapping[str, str]
) -> ClaudeTranscriptWriter | None:
    """The Claude-shaped transcript writer for this run, else ``None``.

    Only constructed when a session id is already known; a self-assigned
    uuid has no id to key the file on until the engine mints one.
    """
    if not session_id:
        return None
    root = transcripts_root(env, fence_dir=fence_base_dir(cwd))
    return ClaudeTranscriptWriter(session_id=session_id, root=root, cwd=cwd)


def main(argv: list[str] | None = None) -> None:
    """Entry point for the ``mock-claude-code`` binary."""
    args_list = sys.argv[1:] if argv is None else list(argv)
    if args_list and args_list[0] == "--version":
        # The health probe shells out to this same binary
        # before argparse ever sees it — mirrors `opencode.py`'s own interception.
        print(_MOCK_VERSION)
        raise SystemExit(0)
    parser = _parser()
    args = parser.parse_args(args_list)
    if args.output_format == _STREAM_JSON and args.print_mode and not args.verbose:
        parser.error("--output-format=stream-json requires --verbose")
    script = _common.read_script(args.prompt)
    if script is None:
        print(_USAGE)
        raise SystemExit(0)

    wire = ClaudeCodeWire(args.output_format)
    is_resume = args.resume is not None
    session_id = args.resume if is_resume else args.session_id
    if args.strict_mcp_config or args.tools is not None:
        from ._claude_tools import run_turn

        try:
            assert_fenced()
        except FenceError as exc:
            print(str(exc), file=sys.stderr)
            raise SystemExit(_common.FENCE_EXIT_CODE) from exc
        session_id = session_id or str(uuid.uuid4())
        text = asyncio.run(run_turn(wire, session_id, script, args.tools, args.allowedTools, args.mcp_config))
        sys.stdout.write(wire.render(RunResult(session_id=session_id, text=text)))
        return
    # Resolved once and shared: a second, independent resolution could disagree with
    # the first about which worktree this run acquired.
    env: Mapping[str, str] = os.environ
    cwd = acquired_worktree(env, Path.cwd())
    transcript = _build_transcript_writer(session_id, cwd=cwd, env=env)
    hooks = build_hook_runner(
        args.settings,
        cwd=cwd,
        env=env,
        session_id=session_id,
        transcript_path=transcript.path if transcript is not None else None,
    )
    code = _common.dispatch(
        wire=wire,
        script=script,
        session_id=session_id,
        is_resume=is_resume,
        transcript=transcript,
        hooks=hooks,
        # Recorded onto the session state, not acted on.
        model=args.model,
        effort=args.effort,
        compaction_window=args.compaction_window,
    )
    raise SystemExit(code)


if __name__ == "__main__":
    main()
