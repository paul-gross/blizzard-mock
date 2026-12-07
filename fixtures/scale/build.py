"""Build a stress-scale world from the 100-chunk world beside this script, reporting each apply's seconds.

``copies`` applies that world once per copy, each with its own ``--prefix`` and ``--seed``, so each copy has its own
project, repository, issues and chunks. ``single`` generates one world of the asked size from those files and applies it
once. Both apply into one tenant, apart from the env's first, whose chunks the env's runner would claim, and first give
it the env shell's forge and credential, which the world names. Rerunning a run writes nothing, and a run stopped
partway is finished by running it again.

    uv run python fixtures/scale/build.py copies --env my-env --count 1000
    uv run python fixtures/scale/build.py single --env my-env --chunks 100000
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import yaml

WORLD = Path(__file__).resolve().parent
CLI = Path(sys.executable).with_name("blizzard-mock-data")
ENV_SHELL = WORLD.parent / "env" / "shell.yaml"
DOCUMENTS = ("shell.yaml", "backlog.yaml", "activity.yaml")


def _load(name: str) -> dict[str, Any]:
    return yaml.safe_load((WORLD / name).read_text(encoding="utf-8"))


def _write(path: Path, document: dict[str, Any], section: str, records: list[dict[str, Any]]) -> None:
    """``document`` with ``section`` holding ``records``, one to a line so a refusal's line names its record."""
    head = {key: value for key, value in document.items() if key != section}
    lines = [f"{json.dumps(key)}: {json.dumps(value)}\n" for key, value in head.items()]
    lines.append(f"{section}:\n")
    lines.extend(f"  - {json.dumps(record)}\n" for record in records)
    path.write_text("".join(lines), encoding="utf-8")


def generate(directory: Path, count: int) -> None:
    """Write a world of ``count`` chunks into ``directory``: the 100-chunk world's records repeated in blocks, every
    key and reference of a block suffixed with its number, so each chunk keeps an issue of its own."""
    backlog, activity = _load("backlog.yaml"), _load("activity.yaml")
    issues: list[dict[str, Any]] = backlog["issues"]
    chunks: list[dict[str, Any]] = activity["chunks"]
    if len(issues) != len(chunks):
        raise SystemExit("the world beside this script holds an unequal number of issues and chunks")
    made_issues: list[dict[str, Any]] = []
    made_chunks: list[dict[str, Any]] = []
    for index in range(count):
        block, position = divmod(index, len(chunks))
        suffix = f"-{block + 1}"
        issue, chunk = issues[position], chunks[position]
        made_issues.append({**issue, "key": issue["key"] + suffix})
        made = {**chunk, "key": chunk["key"] + suffix, "work": [key + suffix for key in chunk["work"]]}
        if "after" in chunk:
            made["after"] = [key + suffix for key in chunk["after"]]
        made_chunks.append(made)
    shutil.copy(WORLD / "shell.yaml", directory / "shell.yaml")
    _write(directory / "backlog.yaml", backlog, "issues", made_issues)
    _write(directory / "activity.yaml", activity, "chunks", made_chunks)


def apply(label: str, documents: list[Path], env: str, tenant: str, prefix: str = "", seed: int = 1) -> None:
    """Run one apply and print its seconds and counts; a failed or unreconciled one ends the run with its exit code."""
    command = [str(CLI), "fixture", "apply", *map(str, documents), "--env", env, "--tenant", tenant]
    result = subprocess.run(
        [*command, "--prefix", prefix, "--seed", str(seed), "--report", "json"], capture_output=True, text=True
    )
    if result.returncode:
        sys.stderr.write(result.stdout + result.stderr)
        print(f"{label}: apply exited {result.returncode}", file=sys.stderr)
        raise SystemExit(result.returncode)
    report = json.loads(result.stdout)
    print(f"{label}: {report['seconds']}s, created {json.dumps(report['created'], sort_keys=True)}", flush=True)


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--env", required=True, help="Feature environment to apply to.")
    shared.add_argument("--tenant", default="scale", help="Tenant to build in, created when absent.")
    modes = parser.add_subparsers(dest="mode", required=True)
    copies = modes.add_parser("copies", parents=[shared], help="Apply the 100-chunk world once per copy.")
    copies.add_argument("--count", type=_positive, default=1000, help="How many copies.")
    single = modes.add_parser("single", parents=[shared], help="Generate one world and apply it once.")
    single.add_argument("--chunks", type=_positive, default=100_000, help="How many chunks it holds.")
    args = parser.parse_args()

    started = time.monotonic()
    apply("env shell", [ENV_SHELL], args.env, args.tenant)
    if args.mode == "copies":
        documents = [WORLD / name for name in DOCUMENTS]
        for copy in range(1, args.count + 1):
            apply(f"copy {copy}/{args.count}", documents, args.env, args.tenant, f"s{copy}-", copy)
    else:
        with tempfile.TemporaryDirectory(prefix="scale-world-", dir=os.environ.get("BLIZZARD_TMPDIR")) as directory:
            generate(Path(directory), args.chunks)
            apply(f"world of {args.chunks} chunks", [Path(directory)], args.env, args.tenant, "one-", 1)
    print(f"done in {time.monotonic() - started:.1f}s")


if __name__ == "__main__":
    main()
