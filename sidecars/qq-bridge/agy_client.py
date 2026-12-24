"""Async wrapper around the Antigravity `agentapi` CLI and workspace model config."""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import shutil
from pathlib import Path
from urllib.parse import unquote, urlparse

_LABELED_ID_RE = re.compile(
    r"(?i)\bconversation[_\s-]?id\s*[:=]\s*[\"']?([A-Za-z0-9][A-Za-z0-9._-]*)[\"']?"
)
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_CONV_PREFIX_RE = re.compile(r"\bconv_[A-Za-z0-9_-]+\b")
_WIN_DRIVE_URI_PATH_RE = re.compile(r"^/[A-Za-z]:")
_JSON_ID_KEYS = ("conversation_id", "conversationId", "id")

WORKSPACE_CONFIG_FILENAME = ".agy-qqbot.json"
DEFAULT_FLASH_LOW_MODEL = "gemini-4-hydrogen-low"


# Canonical kebab-case model IDs verified against `agy models` and `agentapi --model=`.
MODEL_PRESETS: list[dict[str, object]] = [
    {
        "index": "1",
        "model": "gemini-4-hydrogen-low",
        "label": "氢低 / Flash低 (gemini-4-hydrogen-low)",
        "aliases": (
            "1",
            "氢低",
            "氢轻",
            "flash低",
            "flash轻",
            "flash-low",
            "flash low",
            "hydrogen-low",
            "gemini hydrogen (low)",
            "gemini 4 hydrogen (low)",
        ),
    },
    {
        "index": "2",
        "model": "gemini-4-hydrogen-medium",
        "label": "氢中 / Flash中 (gemini-4-hydrogen-medium)",
        "aliases": (
            "2",
            "氢中",
            "flash中",
            "flash-medium",
            "hydrogen-medium",
            "gemini hydrogen (medium)",
            "gemini 4 hydrogen (medium)",
        ),
    },
    {
        "index": "3",
        "model": "gemini-4-hydrogen-high",
        "label": "氢高 / Flash高 (gemini-4-hydrogen-high)",
        "aliases": (
            "3",
            "氢高",
            "flash高",
            "flash-high",
            "hydrogen-high",
            "gemini hydrogen (high)",
            "gemini 4 hydrogen (high)",
        ),
    },
    {
        "index": "4",
        "model": "gemini-helium-low",
        "label": "氦轻 / 氦低 (gemini-helium-low)",
        "aliases": (
            "4",
            "氦轻",
            "氦低",
            "helium-low",
            "gemini helium (low)",
        ),
    },
    {
        "index": "5",
        "model": "gemini-helium-medium",
        "label": "氦中 (gemini-helium-medium)",
        "aliases": ("5", "氦中", "helium-medium", "gemini helium (medium)"),
    },
    {
        "index": "6",
        "model": "gemini-helium-high",
        "label": "氦高 (gemini-helium-high)",
        "aliases": ("6", "氦高", "helium-high", "gemini helium (high)"),
    },
    {
        "index": "7",
        "model": "gemini-4-neon-low",
        "label": "霓虹低 (gemini-4-neon-low)",
        "aliases": ("7", "霓虹低", "neon-low", "gemini neon (low)", "gemini 4 neon (low)"),
    },
    {
        "index": "8",
        "model": "gemini-4-neon-medium",
        "label": "霓虹中 (gemini-4-neon-medium)",
        "aliases": (
            "8",
            "霓虹中",
            "neon-medium",
            "gemini neon (medium)",
            "gemini 4 neon (medium)",
        ),
    },
    {
        "index": "9",
        "model": "gemini-4-neon-high",
        "label": "霓虹高 (gemini-4-neon-high)",
        "aliases": (
            "9",
            "霓虹高",
            "neon-high",
            "gemini neon (high)",
            "gemini 4 neon (high)",
        ),
    },
    {
        "index": "10",
        "model": "gemini-4-carbon-medium",
        "label": "碳中 (gemini-4-carbon-medium)",
        "aliases": (
            "10",
            "碳中",
            "carbon-medium",
            "gemini carbon (medium)",
            "gemini 4 carbon (medium)",
        ),
    },
    {
        "index": "11",
        "model": "gemini-4-carbon-high",
        "label": "碳高 (gemini-4-carbon-high)",
        "aliases": (
            "11",
            "碳高",
            "carbon-high",
            "gemini carbon (high)",
            "gemini 4 carbon (high)",
        ),
    },
    {
        "index": "12",
        "model": "flash_lite",
        "label": "Flash Lite 极速 (flash_lite)",
        "aliases": ("12", "flash_lite", "flash-lite", "flash lite", "极速", "gemini-3.5-flash-lite"),
    },
]

_EXTRA_MODEL_ALIASES: dict[str, str] = {
    "氢超高": "gemini-4-hydrogen-xhigh",
    "gemini hydrogen (xhigh)": "gemini-4-hydrogen-xhigh",
    "氦超高": "gemini-helium-xhigh",
    "gemini helium (xhigh)": "gemini-helium-xhigh",
    "霓虹超高": "gemini-4-neon-xhigh",
    "gemini neon (xhigh)": "gemini-4-neon-xhigh",
    "碳低": "gemini-4-carbon-low",
    "gemini carbon (low)": "gemini-4-carbon-low",
    "orchestrator (neon)": "gemini-pro-orchestrator-neon",
    "orchestrator (carbon)": "gemini-pro-orchestrator",
    "claude opus 5.5 (low)": "claude-opus-5-5-low",
    "claude opus 5.5 (medium)": "claude-opus-5-5-medium",
    "claude opus 5.5 (high)": "claude-opus-5-5-high",
    "claude sonnet 5.5 (low)": "claude-sonnet-5-5-low",
    "claude sonnet 5.5 (medium)": "claude-sonnet-5-5-medium",
    "claude sonnet 5.5 (high)": "claude-sonnet-5-5-high",
}

_DEFAULT_MODEL_SENTINELS = {
    "0",
    "none",
    "null",
    "default",
    "auto",
    "reset",
    "-",
    "默认",
    "清除",
    "跟随默认",
}

_MODEL_ALIAS_MAP: dict[str, str] = {}
_MODEL_LABEL_MAP: dict[str, str] = {}
for _preset in MODEL_PRESETS:
    _target = str(_preset["model"])
    _MODEL_LABEL_MAP[_target.lower()] = str(_preset["label"])
    for _alias in _preset["aliases"]:  # type: ignore[union-attr]
        _MODEL_ALIAS_MAP[str(_alias).lower()] = _target
    _MODEL_ALIAS_MAP[_target.lower()] = _target

for _extra_alias, _extra_target in _EXTRA_MODEL_ALIASES.items():
    _MODEL_ALIAS_MAP[_extra_alias.lower()] = _extra_target


def normalize_model_name(raw: str | None) -> str:
    """Normalize an optional model ID, UI display name, index, or Chinese alias.

    Returns an empty string for system-default sentinels.
    """
    val = (raw or "").strip()
    if not val:
        return ""
    low = val.lower()
    if low in _DEFAULT_MODEL_SENTINELS:
        return ""
    if low in _MODEL_ALIAS_MAP:
        return _MODEL_ALIAS_MAP[low]
    return val


def format_model_display(model_id: str | None) -> str:
    """Return a human-friendly display label for a normalized model ID."""
    normalized = normalize_model_name(model_id)
    if not normalized:
        return "跟随 Antigravity 默认"
    return _MODEL_LABEL_MAP.get(normalized.lower(), normalized)


def format_model_menu(current_model: str, lang: str = "zh") -> str:
    """Format the current model and numbered Chinese+English preset menu."""
    display = format_model_display(current_model)
    lines = [
        f"当前工作区锁定模型：{display}",
        "",
        "可选模型列表（仅影响当前 QQ 绑定工作区，与其他工作区互不干扰）：",
        "0. 默认 / default / 跟随默认（跟随 Antigravity 默认）",
    ]
    for preset in MODEL_PRESETS:
        lines.append(f"{preset['index']}. {preset['label']}")
    lines.extend(
        [
            "",
            "用法示例：/model 1（氢低/Flash低）、/model 氦轻、/model 霓虹中、/model 0",
        ]
    )
    return "\n".join(lines)


def normalize_workspace_path(uri_or_path: str) -> str:
    """Convert a `file://` URI or local path string to a clean OS path."""
    raw = (uri_or_path or "").strip()
    if not raw:
        return ""

    if raw.lower().startswith("file://"):
        parsed = urlparse(raw)
        path = unquote(parsed.path or "")
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            path = f"//{parsed.netloc}{path}"
        elif _WIN_DRIVE_URI_PATH_RE.match(path):
            path = path[1:]
        return os.path.normpath(path)

    if _WIN_DRIVE_URI_PATH_RE.match(raw):
        return os.path.normpath(raw[1:])

    return raw


def normalize_workspace_key(uri_or_path: str) -> str:
    """Return a stable dictionary key for a workspace path."""
    norm = normalize_workspace_path(uri_or_path)
    if not norm:
        return ""
    cleaned = os.path.normpath(norm)
    return cleaned.lower() if os.name == "nt" else cleaned


def load_workspace_model_config(workspace_path: str) -> str | None:
    """Load an optional pinned model from ``<workspace>/.agy-qqbot.json``.

    Returns:
        Normalized model ID string (empty string if explicitly set to ``default``),
        or ``None`` if no workspace config file or model key is defined.
    """
    norm = normalize_workspace_path(workspace_path)
    if not norm:
        return None
    cfg_path = Path(norm) / WORKSPACE_CONFIG_FILENAME
    if not cfg_path.is_file():
        return None
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    for key in ("model", "default_model"):
        if key in data and data[key] is not None:
            return normalize_model_name(str(data[key]))
    return None


def save_workspace_model_config(workspace_path: str, model: str) -> bool:
    """Persist ``model`` into ``<workspace>/.agy-qqbot.json`` atomically."""
    norm = normalize_workspace_path(workspace_path)
    if not norm:
        return False
    ws_dir = Path(norm)
    if not ws_dir.is_dir():
        return False
    cfg_path = ws_dir / WORKSPACE_CONFIG_FILENAME
    existing: dict[str, object] = {}
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, json.JSONDecodeError, TypeError):
            existing = {}
    existing["model"] = normalize_model_name(model) or "default"
    existing.pop("default_model", None)
    tmp_path = cfg_path.parent / f".{cfg_path.name}.{secrets.token_hex(8)}.tmp"
    try:
        tmp_path.write_text(
            json.dumps(existing, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        tmp_path.replace(cfg_path)
        return True
    except OSError:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        return False


def _extract_id_from_json(text: str) -> str | None:
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None
    if isinstance(data, dict):
        for key in _JSON_ID_KEYS:
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def parse_conversation_id(stdout: str, stderr: str = "") -> str | None:
    """Extract a conversation ID from `agentapi new-conversation` output."""
    out = (stdout or "").strip()
    err = (stderr or "").strip()

    if out:
        found = _extract_id_from_json(out)
        if found:
            return found
        for line in out.splitlines():
            stripped = line.strip()
            if stripped.startswith("{") and stripped.endswith("}"):
                found = _extract_id_from_json(stripped)
                if found:
                    return found

    combined = "\n".join(part for part in (out, err) if part)
    if not combined:
        return None

    for pattern in (_LABELED_ID_RE, _UUID_RE, _CONV_PREFIX_RE):
        match = pattern.search(combined)
        if match:
            return match.group(1) if match.lastindex else match.group(0)

    if out:
        tokens = out.split()
        if len(tokens) == 1:
            return tokens[0]

    return None


class AgyClientError(RuntimeError):
    """Raised when an `agentapi` CLI invocation fails."""


class AgyClient:
    """Async client invoking the local `agentapi` executable."""

    def __init__(
        self,
        agentapi_bin: str = "agentapi",
        timeout: float = 30.0,
        default_model: str = "",
    ) -> None:
        self.agentapi_bin = agentapi_bin
        self.timeout = timeout
        self.default_model = normalize_model_name(default_model)

    @staticmethod
    def _unwrap_agentapi_bat(bat_path: str) -> list[str] | None:
        """Extract the underlying language_server.exe command from agentapi.bat to avoid cmd.exe newline/UTF-8 truncation."""
        try:
            content = Path(bat_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        match = re.search(r'"([^"]+language_server\.exe)"\s+agentapi\b', content, re.IGNORECASE)
        if match and os.path.isfile(match.group(1)):
            return [match.group(1), "agentapi"]
        return None

    def _resolve_command(self, args: list[str]) -> list[str]:
        exe = shutil.which(self.agentapi_bin)
        if not exe and self.agentapi_bin == "agentapi":
            bin_dir = Path.home() / ".gemini" / "antigravity" / "bin"
            for candidate in ("agentapi.exe", "agentapi.bat", "agentapi.cmd", "agentapi"):
                path = bin_dir / candidate
                if path.is_file():
                    exe = str(path)
                    break
        target = exe or self.agentapi_bin
        if os.name == "nt" and target.lower().endswith((".bat", ".cmd")):
            unwrapped = self._unwrap_agentapi_bat(target)
            if unwrapped:
                return [*unwrapped, *args]
            raise AgyClientError(
                f"Refusing to execute '{target}' via cmd.exe; could not locate language_server.exe inside wrapper script."
            )
        return [target, *args]

    async def _run(self, args: list[str], cwd: str | None = None) -> tuple[str, str]:
        cmd = self._resolve_command(args)
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
            )
        except OSError as exc:
            raise AgyClientError(
                f"Failed to execute '{self.agentapi_bin}': {exc}"
            ) from exc

        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(),
                timeout=self.timeout,
            )
        except asyncio.TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise AgyClientError(
                f"agentapi command timed out after {self.timeout}s"
            ) from exc

        stdout = stdout_bytes.decode("utf-8", errors="replace")
        stderr = stderr_bytes.decode("utf-8", errors="replace")

        if proc.returncode != 0:
            detail = stderr.strip() or stdout.strip() or f"exit code {proc.returncode}"
            raise AgyClientError(
                f"agentapi {args[0]} failed (exit {proc.returncode}): {detail}"
            )

        return stdout, stderr

    async def new_conversation(
        self,
        prompt: str,
        workspace_path: str = "",
        model: str | None = None,
    ) -> str:
        """Start a new conversation and return its conversation ID."""
        norm_path = normalize_workspace_path(workspace_path)
        cwd: str | None = None
        final_prompt = prompt

        if norm_path:
            if os.path.isdir(norm_path):
                cwd = norm_path
            prefix = f"[Workspace: {norm_path}]"
            if prefix not in final_prompt:
                final_prompt = f"{prefix}\n{final_prompt}"

        resolved_model = (
            normalize_model_name(model) if model is not None else self.default_model
        )
        args = ["new-conversation"]
        if resolved_model:
            args.append(f"--model={resolved_model}")
        args.extend(["--", final_prompt])

        stdout, stderr = await self._run(
            args,
            cwd=cwd,
        )
        conv_id = parse_conversation_id(stdout, stderr)
        if not conv_id:
            raise AgyClientError(
                f"Could not parse conversation ID from output: {stdout.strip()!r}"
            )
        return conv_id

    async def send_message(
        self,
        conversation_id: str,
        prompt: str,
        model: str | None = None,
    ) -> None:
        """Send a follow-up message to an existing conversation as the user."""
        resolved_model = (
            normalize_model_name(model) if model is not None else self.default_model
        )
        args = ["send-message", "--as-user"]
        if resolved_model:
            args.append(f"--model={resolved_model}")
        args.extend(["--", conversation_id, prompt])
        await self._run(args)
