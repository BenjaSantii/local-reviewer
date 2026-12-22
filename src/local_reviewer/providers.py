from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .errors import LocalReviewerError

PROVIDER_ORDER: tuple[str, ...] = ("claude", "codex", "gemini")

PROVIDER_EXECUTABLES: dict[str, str] = {
    "claude": "claude",
    "codex": "codex",
    "gemini": "agy",
}

PROVIDER_DEFAULTS: dict[str, dict[str, str]] = {
    "claude": {
        "model": "claude-opus-5-6",
        "verify_model": "claude-opus-5-6",
        "effort": "high",
        "verify_effort": "high",
    },
    "codex": {
        "model": "gpt-6.1-terra",
        "verify_model": "gpt-6.1-sol",
        "effort": "high",
        "verify_effort": "high",
    },
    "gemini": {
        "model": "gemini-4-neon-high",
        "verify_model": "gemini-4-neon-high",
        "effort": "high",
        "verify_effort": "high",
    },
}

_CLAUDE_MODEL_ALIASES: dict[str, str] = {
    "opus": "claude-opus-5-6",
    "opus5.6": "claude-opus-5-6",
    "opus-5.6": "claude-opus-5-6",
    "opus-5-6": "claude-opus-5-6",
    "opus5.5": "claude-opus-5-5",
    "opus-5.5": "claude-opus-5-5",
    "opus-5-5": "claude-opus-5-5",
}

_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*\n(.*?)\n```\s*$", re.DOTALL)
_MISSING_COMMA_RE = re.compile(r'("|\btrue\b|\bfalse\b|\bnull\b|-?\d+(?:\.\d+)?|\}|\])\s*\n(\s*")')


def resolve_model(provider: str, model: str | None, *, role: str = "review") -> str:
    defaults = PROVIDER_DEFAULTS.get(provider)
    if defaults is None:
        raise LocalReviewerError(f"Unsupported provider: {provider}")
    if model and model.strip():
        chosen = model.strip()
        if provider == "claude":
            return _CLAUDE_MODEL_ALIASES.get(chosen.lower(), chosen)
        return chosen
    key = "verify_model" if role == "verify" else "model"
    return defaults[key]


def resolve_effort(provider: str, effort: str | None, *, role: str = "review") -> str:
    defaults = PROVIDER_DEFAULTS.get(provider)
    if defaults is None:
        raise LocalReviewerError(f"Unsupported provider: {provider}")
    if effort and effort.strip():
        return effort.strip()
    key = "verify_effort" if role == "verify" else "effort"
    return defaults[key]


def available_provider(requested: str) -> str:
    if requested != "auto":
        if requested not in PROVIDER_DEFAULTS:
            raise LocalReviewerError(f"Unsupported provider: {requested}")
        executable = PROVIDER_EXECUTABLES[requested]
        if shutil.which(executable) is None:
            raise LocalReviewerError(f"Provider executable is not available: {executable} (for provider {requested})")
        return requested
    for candidate in PROVIDER_ORDER:
        if shutil.which(PROVIDER_EXECUTABLES[candidate]):
            return candidate
    raise LocalReviewerError("None of claude, codex, or agy (gemini) is available on PATH.")


def _run_provider(
    command: list[str],
    *,
    cwd: Path,
    prompt: str,
    timeout: int,
    strip_env: tuple[str, ...] = (),
) -> subprocess.CompletedProcess[str]:
    env = None
    if strip_env:
        env = {key: value for key, value in os.environ.items() if key not in strip_env}
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            input=prompt,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise LocalReviewerError(f"Provider timed out after {timeout} seconds.") from exc
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "unknown provider failure"
        raise LocalReviewerError(f"Provider exited with {result.returncode}: {detail}")
    return result


def _try_parse_object(text: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _parse_json_text(value: object) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        raise LocalReviewerError("Provider result did not contain structured JSON.")
    text = value.strip()
    fence = _CODE_FENCE_RE.match(text)
    if fence:
        text = fence.group(1).strip()

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as first_error:
        repaired = _MISSING_COMMA_RE.sub(r"\1,\n\2", text)
        parsed = _try_parse_object(repaired)
        if parsed is None:
            start = text.find("{")
            end = text.rfind("}")
            if start != -1 and end > start:
                sliced = text[start : end + 1]
                parsed = _try_parse_object(sliced) or _try_parse_object(
                    _MISSING_COMMA_RE.sub(r"\1,\n\2", sliced)
                )
        if parsed is None:
            raise LocalReviewerError(f"Provider returned invalid JSON: {first_error}") from first_error

    if not isinstance(parsed, dict):
        raise LocalReviewerError("Provider JSON result must be an object.")
    return parsed


def run_codex(
    *,
    root: Path,
    prompt: str,
    schema_path: Path,
    model: str | None,
    timeout: int,
    effort: str | None = None,
    role: str = "review",
    additional_read_paths: tuple[Path, ...] = (),
) -> dict[str, Any]:
    resolved_model = resolve_model("codex", model, role=role)
    resolved_effort = resolve_effort("codex", effort, role=role)
    with tempfile.TemporaryDirectory(prefix="local-reviewer-codex-") as raw:
        output_path = Path(raw) / "review.json"
        command = [
            "codex",
            "exec",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "--ephemeral",
            "--ignore-user-config",
            "--color",
            "never",
            "--model",
            resolved_model,
            "-c",
            f'model_reasoning_effort="{resolved_effort}"',
            "--output-schema",
            str(schema_path),
            "--output-last-message",
            str(output_path),
            "--cd",
            str(root),
        ]
        for path in additional_read_paths:
            command.extend(["--add-dir", str(path)])
        command.append("-")
        _run_provider(command, cwd=root, prompt=prompt, timeout=timeout)
        if not output_path.exists():
            raise LocalReviewerError("Codex completed without writing its final structured response.")
        return _parse_json_text(output_path.read_text())


def run_claude(
    *,
    root: Path,
    prompt: str,
    schema_path: Path,
    model: str | None,
    timeout: int,
    effort: str | None = None,
    role: str = "review",
    additional_read_paths: tuple[Path, ...] = (),
) -> dict[str, Any]:
    resolved_model = resolve_model("claude", model, role=role)
    resolved_effort = resolve_effort("claude", effort, role=role)
    schema = json.dumps(json.loads(schema_path.read_text()), separators=(",", ":"))
    command = [
        "claude",
        "--print",
        "--output-format",
        "json",
        "--json-schema",
        schema,
        "--permission-mode",
        "plan",
        "--no-session-persistence",
        "--safe-mode",
        "--model",
        resolved_model,
        "--effort",
        resolved_effort,
        "--tools",
        "Read,Glob,Grep,Bash",
        "--disallowedTools",
        "Edit,Write,NotebookEdit,WebFetch,WebSearch",
    ]
    for path in additional_read_paths:
        command.extend(["--add-dir", str(path)])
    result = _run_provider(command, cwd=root, prompt=prompt, timeout=timeout, strip_env=("CLAUDECODE",))
    try:
        envelope = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise LocalReviewerError(f"Claude returned an invalid JSON envelope: {exc}") from exc
    if isinstance(envelope, dict) and envelope.get("structured_output") is not None:
        return _parse_json_text(envelope["structured_output"])
    if isinstance(envelope, dict) and envelope.get("result") is not None:
        return _parse_json_text(envelope["result"])
    return _parse_json_text(envelope)


_AGY_READONLY_SETTINGS = json.dumps(
    {
        "permissions": {
            "allow": [
                "command(git:*)",
                "command(rg:*)",
                "command(grep:*)",
                "command(find:*)",
                "command(ls:*)",
                "command(cat:*)",
                "command(head:*)",
                "command(tail:*)",
                "command(sed:*)",
                "command(wc:*)",
            ],
            "deny": [
                "command(git commit:*)",
                "command(git push:*)",
                "command(git checkout:*)",
                "command(git switch:*)",
                "command(git reset:*)",
                "command(git clean:*)",
                "command(git add:*)",
                "command(rm:*)",
                "command(mv:*)",
                "command(cp:*)",
                "command(chmod:*)",
                "command(tee:*)",
            ],
        }
    },
    separators=(",", ":"),
)


def run_gemini(
    *,
    root: Path,
    prompt: str,
    schema_path: Path,
    model: str | None,
    timeout: int,
    effort: str | None = None,
    role: str = "review",
    additional_read_paths: tuple[Path, ...] = (),
) -> dict[str, Any]:
    resolved_model = resolve_model("gemini", model, role=role)
    resolved_effort = resolve_effort("gemini", effort, role=role)
    with tempfile.TemporaryDirectory(prefix="local-reviewer-agy-") as raw:
        extra_dirs = list(additional_read_paths)
        effective_prompt = prompt
        if len(prompt) > 180_000:
            prompt_file = Path(raw) / "review-prompt.md"
            prompt_file.write_text(prompt, encoding="utf-8")
            extra_dirs.append(Path(raw))
            effective_prompt = (
                f"Read the complete review instructions and diff in {prompt_file} "
                "and return ONLY the JSON object matching the provided schema."
            )
        command = [
            "agy",
            "--output-format",
            "json",
            "--json-schema",
            str(schema_path),
            "--sandbox",
            "--settings",
            _AGY_READONLY_SETTINGS,
            "--model",
            resolved_model,
            "--effort",
            resolved_effort,
            "--print-timeout",
            f"{timeout}s",
        ]
        for path in extra_dirs:
            command.extend(["--add-dir", str(path)])
        command.append(f"--print={effective_prompt}")
        result = _run_provider(command, cwd=root, prompt="", timeout=timeout)
    try:
        envelope = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise LocalReviewerError(f"Gemini (agy) returned an invalid JSON envelope: {exc}") from exc
    if isinstance(envelope, dict):
        if envelope.get("error"):
            raise LocalReviewerError(f"Gemini (agy) returned an error: {envelope['error']}")
        status = envelope.get("status")
        if status is not None and str(status).upper() != "SUCCESS":
            raise LocalReviewerError(f"Gemini (agy) finished with status {status}.")
        if envelope.get("structured_output") is not None:
            return _parse_json_text(envelope["structured_output"])
        if envelope.get("denied_actions") and not envelope.get("response"):
            raise LocalReviewerError(
                f"Gemini (agy) denied tool action(s) in headless mode: {envelope['denied_actions']}"
            )
        if envelope.get("response") is not None:
            return _parse_json_text(envelope["response"])
    return _parse_json_text(envelope)


def run_review_provider(
    provider: str,
    *,
    root: Path,
    prompt: str,
    schema_path: Path,
    model: str | None,
    timeout: int,
    effort: str | None = None,
    role: str = "review",
    additional_read_paths: tuple[Path, ...] = (),
) -> dict[str, Any]:
    if provider == "claude":
        return run_claude(
            root=root,
            prompt=prompt,
            schema_path=schema_path,
            model=model,
            timeout=timeout,
            effort=effort,
            role=role,
            additional_read_paths=additional_read_paths,
        )
    if provider == "codex":
        return run_codex(
            root=root,
            prompt=prompt,
            schema_path=schema_path,
            model=model,
            timeout=timeout,
            effort=effort,
            role=role,
            additional_read_paths=additional_read_paths,
        )
    if provider == "gemini":
        return run_gemini(
            root=root,
            prompt=prompt,
            schema_path=schema_path,
            model=model,
            timeout=timeout,
            effort=effort,
            role=role,
            additional_read_paths=additional_read_paths,
        )
    raise LocalReviewerError(f"Unsupported provider: {provider}")
