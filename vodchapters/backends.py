"""Run chapter generation CLIs and normalize their answers."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from . import settings


DEFAULT_ORDER = ("codex", "hermes", "agy")


def backend_order() -> list[str]:
    configured = os.environ.get("CHAPTER_BACKEND", "").strip()
    if configured in ("", "auto"):
        return list(DEFAULT_ORDER)
    order = [name.strip() for name in configured.split(",")]
    for name in order:
        if name not in DEFAULT_ORDER:
            valid = ", ".join(DEFAULT_ORDER)
            raise RuntimeError(f"Unknown CHAPTER_BACKEND {name!r}. Use auto or a comma-separated list of {valid}.")
    return order


def _run(command: list[str], timeout: int, stdin: str = "") -> str:
    try:
        proc = subprocess.run(
            command, input=stdin, text=True, capture_output=True, cwd=settings.ROOT, timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"timed out after {timeout}s") from exc
    if proc.returncode:
        detail = proc.stderr.strip() or proc.stdout.strip()
        raise RuntimeError(f"exit {proc.returncode}: {detail}" if detail else f"exit {proc.returncode}")
    return proc.stdout


def run_codex(prompt: str, _schema: str, timeout: int) -> str:
    with tempfile.TemporaryDirectory() as folder:
        output = Path(folder) / "answer.json"
        _run([
            "/opt/homebrew/bin/codex", "exec", "--skip-git-repo-check", "--ephemeral",
            "--sandbox", "read-only", "--output-schema", str(settings.SCHEMA_PATH),
            "-o", str(output), "-",
        ], timeout, stdin=prompt)
        return output.read_text()


def run_hermes(prompt: str, _schema: str, timeout: int) -> str:
    prompt += '\n\nReturn only the JSON object with a "chapters" array of "start_seconds" and "title" entries.'
    return _run(["hermes", "-t", "file", "-z", prompt], timeout)


def run_agy(prompt: str, schema: str, timeout: int) -> str:
    prompt += "\n\nDo not modify any files."
    stdout = _run([
        str(Path("~/.local/bin/agy").expanduser()), "--output-format", "json",
        "--json-schema", schema, f"--print={prompt}",
    ], timeout)
    result = json.loads(stdout)
    if not isinstance(result, dict):
        raise ValueError("expected an agy JSON response object")
    if result.get("status") != "SUCCESS":
        raise RuntimeError(f"agy status: {result.get('status')!r}")
    if result.get("denied_actions"):
        raise RuntimeError(f"agy denied actions: {result['denied_actions']!r}")
    response = result.get("response")
    if not isinstance(response, str):
        raise ValueError("agy response must be a string")
    return response


def _decode_answer(answer: str) -> dict[str, Any]:
    decoder = json.JSONDecoder()
    offset = 0
    # Decode complete objects so braces in chapter titles do not affect extraction.
    while (start := answer.find("{", offset)) != -1:
        try:
            payload, offset = decoder.raw_decode(answer, start)
        except json.JSONDecodeError:
            offset = start + 1
            continue
        if "chapters" in payload:
            return payload
    raise ValueError("answer did not contain a JSON object with chapters")


def _start_seconds(value: Any) -> int | None:
    if type(value) is int and value >= 0:
        return value
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+(?::[0-5][0-9]){0,2}", value.strip()):
        return None
    seconds = 0
    for field in value.strip().split(":"):
        seconds = seconds * 60 + int(field)
    return seconds


def normalize(answer: str | dict[str, Any]) -> list[dict[str, Any]]:
    """Extract chapters and convert supported timestamp formats to integer seconds."""
    payload = _decode_answer(answer) if isinstance(answer, str) else answer
    chapters = payload.get("chapters") if isinstance(payload, dict) else None
    if not isinstance(chapters, list):
        raise ValueError("answer did not contain a chapters list")
    normalized = []
    for index, chapter in enumerate(chapters, 1):
        if not isinstance(chapter, dict):
            raise ValueError(f"chapter {index} must be an object")
        for key in ("start_seconds", "timestamp", "start", "time"):
            start = _start_seconds(chapter.get(key))
            if start is not None:
                break
        else:
            raise ValueError(f"chapter {index} has no usable start time")
        title = chapter.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ValueError(f"chapter {index} needs a non-empty title string")
        normalized.append({"start_seconds": start, "title": title.strip()})
    return normalized
