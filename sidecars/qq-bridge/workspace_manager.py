"""Cross-workspace discovery, safe file ops, and Antigravity conversation manager.

Usable both as a Python module (imported by the QQ bridge sidecar) and as a CLI
invoked by the bundled ``qqbot-workspace-ops`` skill from inside Antigravity
conversations.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
import uuid
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from agy_client import (
    AgyClient,
    AgyClientError,
    WORKSPACE_CONFIG_FILENAME,
    format_model_display,
    load_workspace_model_config,
    normalize_model_name,
    normalize_workspace_key,
    normalize_workspace_path,
    parse_conversation_id,
    save_workspace_model_config,
)

_DEFAULT_CLI_PROJECT_FILENAME = "default-cli-project.json"
_SKIP_DIR_NAMES = frozenset(
    {".git", "__pycache__", ".pytest_cache", "node_modules", ".venv", "venv"}
)
_ASSISTANT_ROLES = frozenset({"assistant", "model"})
_USER_ROLES = frozenset({"user"})
_SKIP_PART_TYPES = frozenset({"tool_use", "tool_call", "function_call", "thinking", "thought"})

_TASK_COMPLEXITY_MODELS: dict[str, str] = {
    "low": "gemini-4-hydrogen-low",
    "light": "gemini-4-hydrogen-low",
    "simple": "gemini-4-hydrogen-low",
    "简单": "gemini-4-hydrogen-low",
    "轻度": "gemini-4-hydrogen-low",
    "medium": "gemini-helium-medium",
    "moderate": "gemini-helium-medium",
    "中度": "gemini-helium-medium",
    "中等": "gemini-helium-medium",
    "high": "gemini-4-neon-high",
    "heavy": "gemini-4-neon-high",
    "complex": "gemini-4-neon-high",
    "重度": "gemini-4-neon-high",
    "复杂": "gemini-4-neon-high",
    "架构": "gemini-4-neon-high",
}


class WorkspaceManagerError(RuntimeError):
    """Raised when a cross-workspace or conversation operation fails."""


def default_projects_dir() -> Path:
    """Return the Antigravity projects metadata directory."""
    env = os.environ.get("ANTIGRAVITY_PROJECTS_DIR", "").strip()
    if env:
        return Path(env)
    return Path.home() / ".gemini" / "config" / "projects"


def default_app_data_dir() -> Path:
    """Return the Antigravity app data directory."""
    env = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if env:
        return Path(env)
    return Path.home() / ".gemini" / "antigravity"


def resolve_bridge_ipc_path(ipc_path: str | Path | None = None) -> Path | None:
    """Locate the running QQ bridge sidecar ``ipc.json`` file, if present."""
    if ipc_path is not None:
        p = Path(ipc_path)
        return p if p.is_file() else None
    candidates: list[Path] = []
    env_dir = os.environ.get("PLUGIN_DATA", "").strip()
    if env_dir:
        candidates.append(Path(env_dir) / "ipc.json")
    app_data = default_app_data_dir()
    candidates.append(app_data / "plugin_data" / "agy-qqbot-bridge" / "ipc.json")
    candidates.append(app_data / "qqbot-bridge-data" / "ipc.json")
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _call_bridge_ipc(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    ipc_path: str | Path | None = None,
    timeout: float = 3.0,
) -> dict[str, Any]:
    resolved = resolve_bridge_ipc_path(ipc_path)
    if resolved is None:
        return {"ok": False, "error": "bridge_ipc_not_found"}
    try:
        ipc = json.loads(resolved.read_text(encoding="utf-8"))
        host = str(ipc["host"])
        port = int(ipc["port"])
        token = str(ipc["token"])
    except (OSError, KeyError, ValueError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": f"invalid_ipc_file: {exc}"}

    url = f"http://{host}:{port}{path}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"X-Bridge-Token": token}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {"ok": True}
            return parsed if isinstance(parsed, dict) else {"ok": True, "data": parsed}
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            if isinstance(parsed, dict):
                parsed.setdefault("ok", False)
                parsed.setdefault("http_status", exc.code)
                parsed.setdefault("error", str(exc))
                return parsed
        except Exception:  # noqa: BLE001
            pass
        return {"ok": False, "http_status": exc.code, "error": str(exc)}
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": str(exc)}


def notify_bridge_watch_task(
    conversation_id: str,
    *,
    qq_key: str = "",
    workspace_path: str = "",
    workspace_name: str = "",
    title: str = "",
    auto_relay: bool = True,
    auto_wake: bool | None = None,
    ipc_path: str | Path | None = None,
) -> dict[str, Any]:
    """Register a task conversation with the running QQ bridge for stop-hook handoff."""
    payload: dict[str, Any] = {
        "conversation_id": conversation_id,
        "qq_key": qq_key,
        "workspace_path": workspace_path,
        "workspace_name": workspace_name,
        "title": title,
        "status": "running",
        "auto_relay": bool(auto_relay),
    }
    if auto_wake is not None:
        payload["auto_wake"] = bool(auto_wake)
    return _call_bridge_ipc(
        "POST",
        "/api/tasks/watch",
        payload,
        ipc_path=ipc_path,
    )


def notify_bridge_send_conversation(
    conversation_id: str,
    content: str,
    *,
    model: str = "",
    title: str = "",
    watch: bool = True,
    qq_key: str = "",
    workspace_path: str = "",
    workspace_name: str = "",
    auto_relay: bool = True,
    auto_wake: bool | None = None,
    ipc_path: str | Path | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Ask the running QQ bridge sidecar to send a message via official ``--as-user`` IPC."""
    payload: dict[str, Any] = {
        "conversation_id": conversation_id,
        "content": content,
        "model": model,
        "title": title,
        "watch": bool(watch),
        "qq_key": qq_key,
        "workspace_path": workspace_path,
        "workspace_name": workspace_name,
        "auto_relay": bool(auto_relay),
    }
    if auto_wake is not None:
        payload["auto_wake"] = bool(auto_wake)
    return _call_bridge_ipc(
        "POST",
        "/api/convs/send",
        payload,
        ipc_path=ipc_path,
        timeout=timeout,
    )


def notify_bridge_unwatch_task(
    ref: str,
    *,
    ipc_path: str | Path | None = None,
) -> dict[str, Any]:
    """Remove a task conversation from the QQ bridge watch list."""
    return _call_bridge_ipc(
        "POST",
        "/api/tasks/unwatch",
        {"ref": ref},
        ipc_path=ipc_path,
    )


def notify_bridge_send_file(
    file_path: str,
    *,
    qq_key: str = "",
    file_type: str = "auto",
    caption: str = "",
    file_name: str = "",
    ipc_path: str | Path | None = None,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Ask the running QQ bridge sidecar to send a local file (<=5MB Base64) to QQ."""
    resolved = str(Path(os.path.expandvars(os.path.expanduser(file_path))).resolve())
    payload: dict[str, Any] = {
        "file_path": resolved,
        "file_type": (file_type or "auto").strip().lower() or "auto",
    }
    if qq_key.strip():
        payload["qq_key"] = qq_key.strip()
    if caption:
        payload["caption"] = caption
    if file_name.strip():
        payload["file_name"] = file_name.strip()
    return _call_bridge_ipc(
        "POST",
        "/api/send-file",
        payload,
        ipc_path=ipc_path,
        timeout=timeout,
    )


def list_bridge_watched_tasks(
    *,
    status: str = "",
    ipc_path: str | Path | None = None,
) -> dict[str, Any]:
    """Fetch watched cross-workspace tasks from the running QQ bridge."""
    query = f"?status={status.strip()}" if status.strip() else ""
    return _call_bridge_ipc("GET", f"/api/tasks{query}", ipc_path=ipc_path)


_INVALID_PROJECT_NAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)


def sanitize_project_name(name: str) -> str:
    """Validate and sanitize a project folder name for Windows/POSIX filesystems."""
    raw = (name or "").strip()
    if not raw:
        raise WorkspaceManagerError("Project name cannot be empty.")
    if ".." in raw or "/" in raw or "\\" in raw:
        raise WorkspaceManagerError(
            f"Project name must be a single folder name without path separators or '..': {name!r}"
        )
    cleaned = _INVALID_PROJECT_NAME_RE.sub("", raw).strip(" .")
    if not cleaned:
        raise WorkspaceManagerError(f"Project name contains only invalid characters: {name!r}")
    stem = cleaned.split(".", 1)[0].rstrip(" .").lower()
    if cleaned.lower() in _WINDOWS_RESERVED_NAMES or stem in _WINDOWS_RESERVED_NAMES:
        raise WorkspaceManagerError(f"Project name is a reserved filesystem name: {name!r}")
    if len(cleaned) > 100:
        cleaned = cleaned[:100].rstrip(" .")
    return cleaned


def folder_path_to_uri(folder_path: str | Path) -> str:
    """Convert a local directory path into a file:/// URI matching Antigravity projects/*.json."""
    return Path(folder_path).resolve().as_uri()


def _try_official_create_project(
    name: str,
    folder_uri: str,
    *,
    ls_address: str = "",
    csrf_token: str = "",
    timeout: float = 5.0,
) -> dict[str, Any] | None:
    """Try registering a project via Antigravity's official ProjectService HTTP RPC if exposed.

    Returns parsed project metadata dict on success, or ``None`` if the endpoint is
    unavailable (for example, returning HTML SPA fallback or HTTP 404/405).
    """
    addr = ls_address.strip() or _ls_connection_info()[0]
    csrf = csrf_token.strip() or _ls_connection_info()[1]
    if not addr or not csrf:
        return None

    url = f"http://{addr}/product.v1.ProjectService/CreateProject"
    body = {
        "name": name,
        "projectResources": {"resources": [{"folderUri": folder_uri}]},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        },
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            raw = resp.read().decode("utf-8", errors="replace").strip()
            if "json" not in ctype and not raw.startswith("{"):
                return None
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                return None
            proj = parsed.get("project") if isinstance(parsed.get("project"), dict) else parsed
            pid = str(proj.get("id") or "").strip()
            if not pid:
                return None
            return {
                "project_id": pid,
                "name": str(proj.get("name") or name).strip() or name,
            }
    except Exception:  # noqa: BLE001
        return None


def register_workspace_project(
    folder_path: str | Path,
    *,
    name: str = "",
    projects_dir: str | Path | None = None,
    ls_address: str = "",
    csrf_token: str = "",
    prefer_official: bool = True,
) -> dict[str, Any]:
    """Register a local folder as an Antigravity workspace project and verify readability.

    Idempotent: if a workspace already binds the same folder, returns it directly.
    Tries official ``ProjectService/CreateProject`` first when ``prefer_official=True``,
    and cleanly falls back to writing a standard ``projects/<uuid>.json`` file matching
    Antigravity's native schema, followed by immediate verification via ``find_workspace``.
    """
    resolved_dir = Path(folder_path).resolve()
    if not resolved_dir.exists() or not resolved_dir.is_dir():
        raise WorkspaceManagerError(f"Target folder does not exist or is not a directory: {resolved_dir}")

    target_key = normalize_workspace_key(str(resolved_dir))
    for existing in list_workspaces(projects_dir=projects_dir, include_default_cli=True):
        if any(normalize_workspace_key(f) == target_key for f in existing.get("folders") or []):
            return {
                "ok": True,
                "project_id": existing["project_id"],
                "name": existing["name"],
                "primary_folder": existing["primary_folder"],
                "already_registered": True,
                "registration_method": "existing",
                "verified": True,
            }

    display_name = (name or "").strip() or resolved_dir.name
    folder_uri = folder_path_to_uri(resolved_dir)
    method = "project_json"
    project_id = ""

    if prefer_official:
        official = _try_official_create_project(
            display_name,
            folder_uri,
            ls_address=ls_address,
            csrf_token=csrf_token,
        )
        if official is not None:
            project_id = official["project_id"]
            display_name = official["name"]
            method = "official_rpc"

    if not project_id:
        root = Path(projects_dir) if projects_dir is not None else default_projects_dir()
        root.mkdir(parents=True, exist_ok=True)
        project_id = str(uuid.uuid4())
        payload = {
            "id": project_id,
            "name": display_name,
            "projectResources": {
                "resources": [
                    {
                        "folderUri": folder_uri,
                    }
                ]
            },
            "permissionGrants": {
                "v2Migrated": True,
            },
            "settings": {},
            "isWorkspaceOnly": False,
        }
        target_file = root / f"{project_id}.json"
        tmp_file = root / f"{project_id}.json.tmp"
        try:
            tmp_file.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            tmp_file.replace(target_file)
        except OSError as exc:
            raise WorkspaceManagerError(
                f"Failed to write project registration file '{target_file}': {exc}"
            ) from exc

    verified_ws = find_workspace(project_id, projects_dir=projects_dir)
    if method == "project_json":
        if verified_ws is None or normalize_workspace_key(verified_ws.get("primary_folder") or "") != target_key:
            raise WorkspaceManagerError(
                f"Project registration verification failed for '{display_name}' ({project_id})."
            )

    return {
        "ok": True,
        "project_id": project_id,
        "name": verified_ws["name"] if verified_ws else display_name,
        "primary_folder": str(resolved_dir),
        "already_registered": False,
        "registration_method": method,
        "verified": verified_ws is not None or method == "official_rpc",
    }


def create_project(
    name: str,
    *,
    parent_dir: str = "",
    default_workspace: str = "",
    prompt: str = "",
    title: str = "",
    model: str = "",
    complexity: str = "",
    pin_model: str = "",
    watch: bool = True,
    qq_key: str = "",
    auto_relay: bool = True,
    auto_wake: bool = False,
    projects_dir: str | Path | None = None,
    ls_address: str = "",
    csrf_token: str = "",
    ipc_path: str | Path | None = None,
    prefer_official: bool = True,
) -> dict[str, Any]:
    """Create a new empty project folder, register & bind its Antigravity workspace,
    and optionally kick off the initial task conversation (auto-watched for handoff).
    """
    folder_name = sanitize_project_name(name)
    display_name = (name or "").strip() or folder_name

    raw_parent = (parent_dir or "").strip()
    if raw_parent:
        root_str = normalize_workspace_path(os.path.expandvars(os.path.expanduser(raw_parent)))
    else:
        root_str = resolve_projects_root(default_workspace, ipc_path=ipc_path)
    if not root_str:
        raise WorkspaceManagerError(
            "Unable to determine projects root directory. "
            "Set QQ_PROJECTS_ROOT or pass --parent-dir."
        )

    root_path = Path(root_str)
    root_path.mkdir(parents=True, exist_ok=True)
    project_dir = (root_path / folder_name).resolve()
    folder_existed = project_dir.exists()
    if folder_existed and not project_dir.is_dir():
        raise WorkspaceManagerError(f"Target path already exists and is not a directory: {project_dir}")
    project_dir.mkdir(parents=True, exist_ok=True)

    pinned_model = ""
    if (pin_model or "").strip():
        pinned_model = normalize_model_name(pin_model)
        if pinned_model:
            save_workspace_model_config(str(project_dir), pinned_model)

    reg = register_workspace_project(
        project_dir,
        name=display_name,
        projects_dir=projects_dir,
        ls_address=ls_address,
        csrf_token=csrf_token,
        prefer_official=prefer_official,
    )

    result: dict[str, Any] = {
        "ok": True,
        "project_id": reg["project_id"],
        "workspace_name": reg["name"],
        "workspace_folder": str(project_dir),
        "projects_root": str(root_path.resolve()),
        "folder_created": not folder_existed,
        "already_registered": bool(reg.get("already_registered")),
        "registration_method": reg.get("registration_method", "project_json"),
        "verified": bool(reg.get("verified")),
        "pinned_model": pinned_model,
        "pinned_model_display": format_model_display(pinned_model) if pinned_model else "",
    }

    if (prompt or "").strip():
        conv_title = (title or "").strip() or f"{reg['name']} 初始化"
        conv = create_conversation(
            reg["project_id"],
            prompt=prompt.strip(),
            title=conv_title,
            model=model,
            complexity=complexity,
            projects_dir=projects_dir,
            ls_address=ls_address,
            csrf_token=csrf_token,
            watch=watch,
            qq_key=qq_key,
            auto_relay=auto_relay,
            auto_wake=auto_wake,
            ipc_path=ipc_path,
        )
        result["conversation"] = conv

    return result


def format_create_project_reply(result: dict[str, Any]) -> str:
    """Format a compact QQ-friendly confirmation reply for ``create_project``."""
    ws_name = str(result.get("workspace_name") or "(未命名项目)")
    ws_folder = str(result.get("workspace_folder") or "")
    pid = str(result.get("project_id") or "")
    already = bool(result.get("already_registered"))
    method = str(result.get("registration_method") or "project_json")
    method_label = {
        "official_rpc": "官方接口注册",
        "project_json": "标准工作区配置注册（已校验）",
        "existing": "已复用已有工作区绑定",
    }.get(method, method)

    header = f"项目工作区已就绪：{ws_name}" if already else f"已创建并绑定新项目工作区：{ws_name}"
    lines = [
        header,
        f"目录：{ws_folder}",
        f"项目ID：{pid}",
        f"注册方式：{method_label}",
    ]
    if result.get("pinned_model_display"):
        lines.append(f"锁定模型：{result['pinned_model_display']}")

    conv = result.get("conversation")
    if isinstance(conv, dict) and conv.get("conversation_id"):
        cid = str(conv["conversation_id"])
        short_id = cid[:8]
        conv_title = str(conv.get("title") or short_id)
        model_disp = str(conv.get("model_display") or conv.get("model") or "系统默认")
        task_id = conv.get("task_id")
        lines.append("")
        lines.append(f"首轮任务会话已启动：{conv_title} ({short_id})")
        lines.append(f"选用模型：{model_disp}")
        if task_id:
            lines.append(f"已自动加入跟进列表（任务 #{task_id}），完成后会自动推送结果摘要；发送 /attach {task_id} 可直接进入该任务会话。")
        elif conv.get("watched"):
            lines.append("已自动加入跨工作区跟进列表，完成后会自动推送结果摘要。")
    else:
        lines.append("")
        lines.append(f"提示：新目录当前为空，可直接发送 /cd {ws_folder} 切换过去，或直接用自然语言让我在这个新工作区启动开发任务。")
    return "\n".join(lines)


def resolve_projects_root(default_workspace: str = "", *, ipc_path: str | Path | None = None) -> str:
    """Resolve the preferred parent folder for creating new projects.

    Precedence:
    1. ``QQ_PROJECTS_ROOT`` environment variable
    2. ``projects_root`` in ``<default_workspace>/.agy-qqbot.json``
    3. Parent directory of ``default_workspace`` (when valid; if omitted, queries running bridge status)
    """
    env_root = os.environ.get("QQ_PROJECTS_ROOT", "").strip()
    if env_root:
        return normalize_workspace_path(os.path.expandvars(os.path.expanduser(env_root)))

    norm_ws = normalize_workspace_path(default_workspace)
    if not norm_ws:
        status_resp = _call_bridge_ipc("GET", "/api/status", ipc_path=ipc_path, timeout=2.0)
        if status_resp.get("ok") is not False:
            norm_ws = normalize_workspace_path(str(status_resp.get("default_workspace") or ""))

    if norm_ws:
        cfg_path = Path(norm_ws) / WORKSPACE_CONFIG_FILENAME
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    raw_root = str(data.get("projects_root") or "").strip()
                    if raw_root:
                        return normalize_workspace_path(
                            os.path.expandvars(os.path.expanduser(raw_root))
                        )
            except (OSError, json.JSONDecodeError, TypeError):
                pass
        parent = Path(norm_ws).parent
        if str(parent) and parent != Path(norm_ws):
            return str(parent)
    return ""


def recommend_model_for_task(
    explicit_model: str = "",
    complexity: str = "",
    workspace_path: str = "",
) -> str:
    """Resolve the model ID for a new task conversation in another workspace.

    Precedence:
    1. Explicit model (alias, index, or canonical ID; ignores ``auto``)
    2. Complexity tier hint (``low`` / ``medium`` / ``high`` / Chinese equivalents)
    3. Target workspace ``.agy-qqbot.json`` pin (if present)
    4. Empty string (let Antigravity default apply)
    """
    raw = (explicit_model or "").strip()
    if raw and raw.lower() not in {"auto", "智能", "自动"}:
        return normalize_model_name(raw)

    tier = (complexity or "").strip().lower()
    if tier in _TASK_COMPLEXITY_MODELS:
        return _TASK_COMPLEXITY_MODELS[tier]

    if workspace_path:
        ws_pin = load_workspace_model_config(workspace_path)
        if ws_pin is not None:
            return ws_pin

    return ""


def list_workspaces(
    projects_dir: str | Path | None = None,
    include_default_cli: bool = False,
) -> list[dict[str, Any]]:
    """Discover all registered Antigravity workspaces from ``projects/*.json``."""
    root = Path(projects_dir) if projects_dir is not None else default_projects_dir()
    if not root.is_dir():
        return []

    items: list[dict[str, Any]] = []
    for path in sorted(root.glob("*.json")):
        if not include_default_cli and path.name == _DEFAULT_CLI_PROJECT_FILENAME:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue

        project_id = str(data.get("id") or path.stem).strip()
        name = str(data.get("name") or project_id).strip()
        resources = (data.get("projectResources") or {}).get("resources") or []
        folders: list[str] = []
        if isinstance(resources, list):
            for res in resources:
                if not isinstance(res, dict):
                    continue
                uri = str(res.get("folderUri") or "").strip()
                if uri:
                    norm = normalize_workspace_path(uri)
                    if norm and norm not in folders:
                        folders.append(norm)

        primary_folder = folders[0] if folders else ""
        exists = bool(primary_folder and os.path.isdir(primary_folder))
        pinned_model = load_workspace_model_config(primary_folder) if primary_folder else None
        sidecar_info = data.get("sidecar")
        sidecar_id = (
            str(sidecar_info.get("sidecarId") or "").strip()
            if isinstance(sidecar_info, dict)
            else ""
        )

        items.append(
            {
                "project_id": project_id,
                "name": name,
                "primary_folder": primary_folder,
                "folders": folders,
                "exists": exists,
                "sidecar_id": sidecar_id,
                "pinned_model": pinned_model or "",
                "pinned_model_display": format_model_display(pinned_model)
                if pinned_model
                else "",
            }
        )

    items.sort(key=lambda item: (item["name"].lower(), item["project_id"]))
    return items


def find_workspace(
    query: str,
    projects_dir: str | Path | None = None,
) -> dict[str, Any] | None:
    """Resolve a workspace by project ID, name, folder path, or substring."""
    q = (query or "").strip()
    if not q:
        return None
    workspaces = list_workspaces(projects_dir=projects_dir, include_default_cli=True)
    q_low = q.lower()
    q_path_key = normalize_workspace_key(os.path.expandvars(os.path.expanduser(q)))

    # 1. Exact project_id or exact name
    for ws in workspaces:
        if ws["project_id"].lower() == q_low or ws["name"].lower() == q_low:
            return ws

    # 2. Exact folder path match
    if q_path_key:
        for ws in workspaces:
            for folder in ws["folders"]:
                if normalize_workspace_key(folder) == q_path_key:
                    return ws

    # 3. Folder basename exact match
    for ws in workspaces:
        for folder in ws["folders"]:
            if Path(folder).name.lower() == q_low:
                return ws

    # 4. Partial substring match on name or folder path
    for ws in workspaces:
        if q_low in ws["name"].lower():
            return ws
        for folder in ws["folders"]:
            if q_low in folder.lower():
                return ws

    return None


_UNSET_ALLOWED_ROOT_TOKENS = frozenset({"", "none", "null", "default", "auto"})


def parse_allowed_roots(raw: str | None) -> list[Path]:
    """Parse ``QQ_ALLOWED_ROOTS`` (semicolon/comma/newline separated) into resolved Paths."""
    text = (raw or "").strip()
    if text.lower() in _UNSET_ALLOWED_ROOT_TOKENS:
        return []
    roots: list[Path] = []
    seen: set[str] = set()
    for part in re.split(r"[;,\r\n]+", text):
        cleaned = part.strip().strip('"').strip("'").strip()
        if not cleaned or cleaned.lower() in _UNSET_ALLOWED_ROOT_TOKENS:
            continue
        expanded = normalize_workspace_path(os.path.expandvars(os.path.expanduser(cleaned)))
        if not expanded:
            continue
        resolved = Path(expanded).resolve()
        key = normalize_workspace_key(str(resolved))
        if key and key not in seen:
            seen.add(key)
            roots.append(resolved)
    return roots


def is_path_within_roots(target: str | Path, allowed_roots: Sequence[str | Path]) -> bool:
    """Return True if ``target`` resolves inside at least one directory in ``allowed_roots``."""
    if not allowed_roots:
        return False
    try:
        target_norm = Path(os.path.normcase(str(Path(target).resolve())))
    except OSError:
        return False
    for root in allowed_roots:
        try:
            root_norm = Path(os.path.normcase(str(Path(root).resolve())))
            target_norm.relative_to(root_norm)
            return True
        except (OSError, ValueError):
            continue
    return False


def resolve_allowed_roots(
    *,
    explicit_roots: Sequence[str | Path] | None = None,
    default_workspace: str = "",
    projects_dir: str | Path | None = None,
    extra_roots: Sequence[str | Path] | None = None,
) -> list[Path]:
    """Resolve effective allowed root directories for workspace/file operations.

    When ``explicit_roots`` or ``QQ_ALLOWED_ROOTS`` is configured, only those roots are
    allowed. Otherwise, defaults to all registered workspaces, ``default_workspace``,
    their non-drive-root parent directories (for ``/newproject`` sibling projects),
    configured ``projects_root``, and any caller-supplied ``extra_roots``.
    """
    roots: list[Path] = []
    seen: set[str] = set()

    def _add(raw_path: str | Path, *, include_parent: bool = False) -> None:
        raw_str = str(raw_path or "").strip()
        if not raw_str:
            return
        expanded = normalize_workspace_path(os.path.expandvars(os.path.expanduser(raw_str)))
        if not expanded:
            return
        resolved = Path(expanded).resolve()
        key = normalize_workspace_key(str(resolved))
        if key and key not in seen:
            seen.add(key)
            roots.append(resolved)
        if include_parent:
            parent = resolved.parent
            if parent != resolved and parent.parent != parent:
                p_key = normalize_workspace_key(str(parent))
                if p_key and p_key not in seen:
                    seen.add(p_key)
                    roots.append(parent)

    if explicit_roots:
        for item in explicit_roots:
            _add(item, include_parent=False)
        if roots:
            return roots

    env_roots = parse_allowed_roots(os.environ.get("QQ_ALLOWED_ROOTS"))
    if env_roots:
        return env_roots

    for ws in list_workspaces(projects_dir=projects_dir, include_default_cli=True):
        for folder in ws.get("folders") or []:
            _add(folder, include_parent=True)

    eff_default = (default_workspace or os.environ.get("QQ_DEFAULT_WORKSPACE", "")).strip()
    if eff_default:
        _add(eff_default, include_parent=True)
        cfg_file = Path(normalize_workspace_path(os.path.expandvars(os.path.expanduser(eff_default)))) / WORKSPACE_CONFIG_FILENAME
        if cfg_file.is_file():
            try:
                cfg_data = json.loads(cfg_file.read_text(encoding="utf-8"))
                if isinstance(cfg_data, dict):
                    pr = str(cfg_data.get("projects_root") or "").strip()
                    if pr:
                        _add(pr, include_parent=False)
            except (OSError, json.JSONDecodeError, TypeError):
                pass

    env_projects_root = os.environ.get("QQ_PROJECTS_ROOT", "").strip()
    if env_projects_root:
        _add(env_projects_root, include_parent=False)

    if extra_roots:
        for item in extra_roots:
            _add(item, include_parent=False)

    return roots


def resolve_workspace_directory(
    workspace_or_path: str,
    projects_dir: str | Path | None = None,
    allowed_roots: Sequence[str | Path] | None = None,
) -> tuple[Path, dict[str, Any] | None]:
    """Resolve a workspace name, project ID, or local directory path to ``(Path, ws_meta)``."""
    raw = (workspace_or_path or "").strip()
    if not raw:
        raise WorkspaceManagerError("Workspace name, project ID, or path is required.")

    explicit = (
        [Path(os.path.expandvars(os.path.expanduser(str(p)))).resolve() for p in allowed_roots if str(p).strip()]
        if allowed_roots
        else parse_allowed_roots(os.environ.get("QQ_ALLOWED_ROOTS"))
    )

    ws = find_workspace(raw, projects_dir=projects_dir)
    if ws is not None and ws.get("primary_folder"):
        ws_path = Path(ws["primary_folder"]).resolve()
        if explicit and not is_path_within_roots(ws_path, explicit):
            raise WorkspaceManagerError(
                f"Workspace directory is outside allowed roots: {ws_path}"
            )
        return ws_path, ws

    expanded = normalize_workspace_path(os.path.expandvars(os.path.expanduser(raw)))
    candidate = Path(expanded)
    if candidate.exists() and candidate.is_dir():
        resolved = candidate.resolve()
        roots = resolve_allowed_roots(explicit_roots=allowed_roots, projects_dir=projects_dir)
        if not roots or not is_path_within_roots(resolved, roots):
            raise WorkspaceManagerError(
                f"Directory is outside allowed workspace roots: {resolved}"
            )
        return resolved, ws

    raise WorkspaceManagerError(f"Workspace or directory not found: {workspace_or_path}")


def _resolve_safe_subpath(root: Path, rel_path: str) -> Path:
    """Resolve ``rel_path`` inside ``root`` and block path traversal escapes."""
    root_resolved = root.resolve()
    rel = (rel_path or "").strip()
    if not rel or rel in {".", "./", ".\\"}:
        return root_resolved

    candidate = Path(rel)
    target = candidate.resolve() if candidate.is_absolute() else (root_resolved / candidate).resolve()
    try:
        target.relative_to(root_resolved)
    except ValueError as exc:
        raise WorkspaceManagerError(
            f"Path escapes target workspace '{root_resolved}': {rel_path}"
        ) from exc
    return target


def list_workspace_files(
    workspace_or_path: str,
    rel_path: str = "",
    max_depth: int = 2,
    max_entries: int = 120,
    projects_dir: str | Path | None = None,
) -> dict[str, Any]:
    """List files and subdirectories inside a workspace safely."""
    ws_root, ws_meta = resolve_workspace_directory(workspace_or_path, projects_dir=projects_dir)
    base_dir = _resolve_safe_subpath(ws_root, rel_path)
    if not base_dir.exists():
        raise WorkspaceManagerError(f"Path does not exist: {base_dir}")
    if not base_dir.is_dir():
        raise WorkspaceManagerError(f"Path is not a directory: {base_dir}")

    depth_limit = max(1, min(int(max_depth), 6))
    entry_limit = max(1, min(int(max_entries), 500))
    entries: list[dict[str, Any]] = []
    truncated = False

    def _walk(current: Path, depth: int) -> None:
        nonlocal truncated
        if depth > depth_limit or truncated:
            return
        try:
            children = sorted(current.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError:
            return
        for child in children:
            if child.name in _SKIP_DIR_NAMES:
                continue
            if len(entries) >= entry_limit:
                truncated = True
                return
            rel_str = str(child.relative_to(ws_root)).replace("\\", "/")
            is_dir = child.is_dir()
            size = 0
            if not is_dir:
                try:
                    size = child.stat().st_size
                except OSError:
                    size = 0
            entries.append(
                {
                    "path": rel_str,
                    "type": "dir" if is_dir else "file",
                    "size": size,
                }
            )
            if is_dir and depth < depth_limit:
                _walk(child, depth + 1)

    _walk(base_dir, 1)
    return {
        "ok": True,
        "workspace": ws_meta["name"] if ws_meta else ws_root.name,
        "root": str(ws_root),
        "base": str(base_dir),
        "entries": entries,
        "truncated": truncated,
    }


def read_workspace_file(
    workspace_or_path: str,
    rel_path: str,
    max_bytes: int = 32768,
    projects_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Read a UTF-8 text file inside a workspace with size clamping."""
    ws_root, ws_meta = resolve_workspace_directory(workspace_or_path, projects_dir=projects_dir)
    target = _resolve_safe_subpath(ws_root, rel_path)
    if not target.is_file():
        raise WorkspaceManagerError(f"File not found: {target}")
    raw_bytes = target.read_bytes()
    limit = max(256, min(int(max_bytes), 262144))
    truncated = len(raw_bytes) > limit
    text = raw_bytes[:limit].decode("utf-8", errors="replace")
    return {
        "ok": True,
        "workspace": ws_meta["name"] if ws_meta else ws_root.name,
        "path": str(target),
        "size": len(raw_bytes),
        "truncated": truncated,
        "content": text,
    }


def make_workspace_dir(
    workspace_or_path: str,
    rel_path: str,
    projects_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Create a directory inside a workspace."""
    ws_root, ws_meta = resolve_workspace_directory(workspace_or_path, projects_dir=projects_dir)
    target = _resolve_safe_subpath(ws_root, rel_path)
    target.mkdir(parents=True, exist_ok=True)
    return {
        "ok": True,
        "workspace": ws_meta["name"] if ws_meta else ws_root.name,
        "path": str(target),
    }


def write_workspace_file(
    workspace_or_path: str,
    rel_path: str,
    content: str,
    confirm_overwrite: bool = False,
    projects_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Write a text file inside a workspace; requires confirmation to overwrite non-empty files."""
    ws_root, ws_meta = resolve_workspace_directory(workspace_or_path, projects_dir=projects_dir)
    target = _resolve_safe_subpath(ws_root, rel_path)
    if target.is_dir():
        raise WorkspaceManagerError(f"Target path is a directory: {target}")
    if target.is_file() and target.stat().st_size > 0 and not confirm_overwrite:
        return {
            "ok": False,
            "requires_confirmation": True,
            "action": "overwrite_file",
            "target": str(target),
            "size": target.stat().st_size,
            "message": f"目标文件非空，覆盖前需要用户确认：{target}",
        }
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return {
        "ok": True,
        "workspace": ws_meta["name"] if ws_meta else ws_root.name,
        "path": str(target),
        "bytes": len(content.encode("utf-8")),
    }


def move_workspace_path(
    src_workspace_or_path: str,
    src_rel: str,
    dst_workspace_or_path: str,
    dst_rel: str,
    confirm_overwrite: bool = False,
    projects_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Move or rename a file/directory within or across workspaces with overwrite guard."""
    src_root, _ = resolve_workspace_directory(src_workspace_or_path, projects_dir=projects_dir)
    dst_root, _ = resolve_workspace_directory(dst_workspace_or_path, projects_dir=projects_dir)
    src_target = _resolve_safe_subpath(src_root, src_rel)
    dst_target = _resolve_safe_subpath(dst_root, dst_rel)

    if not src_target.exists():
        raise WorkspaceManagerError(f"Source path not found: {src_target}")
    if src_target == src_root:
        raise WorkspaceManagerError("Refusing to move the workspace root directory itself.")

    if dst_target.exists():
        non_empty = (dst_target.is_file() and dst_target.stat().st_size > 0) or (
            dst_target.is_dir() and any(dst_target.iterdir())
        )
        if non_empty and not confirm_overwrite:
            return {
                "ok": False,
                "requires_confirmation": True,
                "action": "overwrite_on_move",
                "source": str(src_target),
                "target": str(dst_target),
                "message": f"移动目标已存在且非空，覆盖前需要用户确认：{dst_target}",
            }
        if dst_target.is_file():
            dst_target.unlink()
        elif dst_target.is_dir():
            shutil.rmtree(dst_target)

    dst_target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src_target), str(dst_target))
    return {
        "ok": True,
        "source": str(src_target),
        "target": str(dst_target),
    }


def delete_workspace_path(
    workspace_or_path: str,
    rel_path: str,
    confirm: bool = False,
    projects_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Delete a file or directory inside a workspace; always requires explicit confirmation."""
    ws_root, _ = resolve_workspace_directory(workspace_or_path, projects_dir=projects_dir)
    target = _resolve_safe_subpath(ws_root, rel_path)
    if target == ws_root:
        raise WorkspaceManagerError("Refusing to delete the workspace root directory itself.")
    if not target.exists():
        raise WorkspaceManagerError(f"Path not found: {target}")
    if not confirm:
        return {
            "ok": False,
            "requires_confirmation": True,
            "action": "delete_path",
            "target": str(target),
            "is_dir": target.is_dir(),
            "message": f"删除文件或目录属于高危操作，执行前需要用户确认：{target}",
        }
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()
    return {"ok": True, "deleted": str(target)}


# ---------------------------------------------------------------------------
# Antigravity ConversationService HTTP + SQLite fallback + agentapi transport
# ---------------------------------------------------------------------------


def _ls_connection_info() -> tuple[str, str]:
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    return addr, csrf


def _call_conversation_service(
    method: str,
    body: dict[str, Any],
    *,
    ls_address: str = "",
    csrf_token: str = "",
    timeout: float = 15.0,
) -> dict[str, Any]:
    addr = ls_address.strip() or os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = csrf_token.strip() or os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not csrf:
        raise WorkspaceManagerError(
            "ConversationService HTTP environment (ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN) is unavailable."
        )
    url = f"http://{addr}/product.v1.ConversationService/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        },
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:400]
        raise WorkspaceManagerError(
            f"ConversationService/{method} HTTP {exc.code}: {detail}"
        ) from exc
    except Exception as exc:  # noqa: BLE001
        raise WorkspaceManagerError(f"ConversationService/{method} failed: {exc}") from exc


def _normalize_api_conversation(
    conv: dict[str, Any],
    ws_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    meta = conv.get("metadata") or {}
    ann = conv.get("annotations") or {}
    state = conv.get("state") or {}
    project_id = str(meta.get("projectId") or "").strip()
    ws = ws_by_id.get(project_id)
    title = str(ann.get("title") or state.get("summary") or "").strip() or "(无标题)"
    return {
        "conversation_id": str(conv.get("id") or "").strip(),
        "project_id": project_id,
        "workspace_name": ws["name"] if ws else "",
        "workspace_folder": ws["primary_folder"] if ws else "",
        "title": title,
        "run_state": str(state.get("runState") or "RUN_STATE_IDLE"),
        "update_time": str(state.get("updateTime") or meta.get("createTime") or ""),
        "archived": bool(ann.get("archived")),
        "pinned": bool(ann.get("pinned")),
        "starred": bool(ann.get("starred")),
        "tags": list(ann.get("tags") or meta.get("tags") or []),
        "source": "conversation_service",
    }


def _list_conversations_from_db(
    *,
    project_id: str = "",
    workspace_folder: str = "",
    limit: int = 20,
    app_data_dir: str | Path | None = None,
    ws_by_id: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    data_root = Path(app_data_dir) if app_data_dir is not None else default_app_data_dir()
    db_path = data_root / "conversation_summaries.db"
    if not db_path.is_file():
        return []

    ws_map = ws_by_id or {}
    target_ws_key = normalize_workspace_key(workspace_folder) if workspace_folder else ""
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    results: list[dict[str, Any]] = []
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=3.0)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT conversation_id, title, preview, last_modified_time,
                       workspace_uris, status, project_id, parent_conversation_id,
                       not_fully_idle
                FROM conversation_summaries
                WHERE COALESCE(parent_conversation_id, '') = ''
                ORDER BY last_modified_time DESC
                LIMIT ?
                """,
                (max(limit * 4, 80),),
            ).fetchall()
    except sqlite3.Error:
        return []

    for row in rows:
        row_pid = str(row["project_id"] or "").strip()
        raw_uris = str(row["workspace_uris"] or "").strip()
        folders: list[str] = []
        if raw_uris:
            try:
                parsed = json.loads(raw_uris)
                if isinstance(parsed, list):
                    folders = [normalize_workspace_path(str(u)) for u in parsed if u]
            except json.JSONDecodeError:
                pass
        primary_folder = folders[0] if folders else ""
        if project_id and row_pid != project_id:
            if not target_ws_key or normalize_workspace_key(primary_folder) != target_ws_key:
                continue
        elif target_ws_key:
            folder_keys = {normalize_workspace_key(f) for f in folders}
            if target_ws_key not in folder_keys:
                continue

        ws = ws_map.get(row_pid)
        title = str(row["title"] or row["preview"] or "").strip() or "(无标题)"
        run_state = "RUN_STATE_RUNNING" if row["not_fully_idle"] else "RUN_STATE_IDLE"
        results.append(
            {
                "conversation_id": str(row["conversation_id"]),
                "project_id": row_pid,
                "workspace_name": ws["name"] if ws else (Path(primary_folder).name if primary_folder else ""),
                "workspace_folder": (ws["primary_folder"] if ws else primary_folder),
                "title": title,
                "run_state": run_state,
                "update_time": str(row["last_modified_time"] or ""),
                "archived": False,
                "pinned": False,
                "starred": False,
                "tags": [],
                "source": "summaries_db",
            }
        )
        if len(results) >= limit:
            break
    return results


def list_conversations(
    workspace: str = "",
    project_id: str = "",
    limit: int = 20,
    include_archived: bool = False,
    *,
    projects_dir: str | Path | None = None,
    app_data_dir: str | Path | None = None,
    ls_address: str = "",
    csrf_token: str = "",
) -> list[dict[str, Any]]:
    """List Antigravity conversations across all workspaces or filtered to one workspace."""
    workspaces = list_workspaces(projects_dir=projects_dir, include_default_cli=True)
    ws_by_id = {w["project_id"]: w for w in workspaces}

    resolved_pid = project_id.strip()
    resolved_folder = ""
    if workspace and not resolved_pid:
        ws = find_workspace(workspace, projects_dir=projects_dir)
        if ws is not None:
            resolved_pid = ws["project_id"]
            resolved_folder = ws["primary_folder"]
        else:
            resolved_folder = normalize_workspace_path(
                os.path.expandvars(os.path.expanduser(workspace))
            )

    clamped = max(1, min(int(limit), 100))
    addr = ls_address.strip() or _ls_connection_info()[0]
    csrf = csrf_token.strip() or _ls_connection_info()[1]

    if addr and csrf:
        payload: dict[str, Any] = {
            "pageSize": clamped,
            "includeArchived": bool(include_archived),
            "parentConversationId": "",
        }
        if resolved_pid:
            payload["projectId"] = resolved_pid
        try:
            resp = _call_conversation_service(
                "ListConversations",
                payload,
                ls_address=addr,
                csrf_token=csrf,
            )
            raw_convs = resp.get("conversations") or []
            if isinstance(raw_convs, list):
                return [_normalize_api_conversation(c, ws_by_id) for c in raw_convs[:clamped]]
        except WorkspaceManagerError:
            pass

    return _list_conversations_from_db(
        project_id=resolved_pid,
        workspace_folder=resolved_folder,
        limit=clamped,
        app_data_dir=app_data_dir,
        ws_by_id=ws_by_id,
    )


def _validate_conversation_id(conversation_id: str) -> str:
    """Validate a conversation ID and reject empty or path-traversal values."""
    cid = (conversation_id or "").strip()
    if not cid:
        raise WorkspaceManagerError("conversation_id is required.")
    if ".." in cid or "/" in cid or "\\" in cid or "\x00" in cid:
        raise WorkspaceManagerError(f"Invalid conversation_id: {conversation_id!r}")
    return cid


def get_conversation(
    conversation_id: str,
    *,
    projects_dir: str | Path | None = None,
    app_data_dir: str | Path | None = None,
    ls_address: str = "",
    csrf_token: str = "",
) -> dict[str, Any]:
    """Fetch metadata and run state for a single conversation."""
    cid = _validate_conversation_id(conversation_id)
    workspaces = list_workspaces(projects_dir=projects_dir, include_default_cli=True)
    ws_by_id = {w["project_id"]: w for w in workspaces}

    addr = ls_address.strip() or _ls_connection_info()[0]
    csrf = csrf_token.strip() or _ls_connection_info()[1]
    if addr and csrf:
        resp = _call_conversation_service(
            "GetConversation",
            {"conversationId": cid},
            ls_address=addr,
            csrf_token=csrf,
        )
        conv = resp.get("conversation") if isinstance(resp.get("conversation"), dict) else resp
        return _normalize_api_conversation(conv, ws_by_id)

    for item in _list_conversations_from_db(
        limit=100, app_data_dir=app_data_dir, ws_by_id=ws_by_id
    ):
        if item["conversation_id"] == cid:
            return item
    raise WorkspaceManagerError(f"Conversation not found: {cid}")


def _extract_value_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts: list[str] = []
        for part in value:
            if isinstance(part, str) and part.strip():
                parts.append(part.strip())
            elif isinstance(part, dict):
                ptype = str(part.get("type") or "").lower()
                if ptype in _SKIP_PART_TYPES or "tool_call" in part or "function_call" in part:
                    continue
                txt = part.get("text")
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt.strip())
        return "\n".join(parts).strip()
    if isinstance(value, dict):
        if "text" in value:
            return _extract_value_text(value.get("text"))
        if "content" in value:
            return _extract_value_text(value.get("content"))
    return ""


def _parse_transcript_entry(entry: dict[str, Any]) -> tuple[str, str] | None:
    role = str(entry.get("role") or "").lower()
    source = str(entry.get("source") or "").lower()
    etype = str(entry.get("type") or "").lower()
    msg = entry.get("message")
    msg_role = str(msg.get("role") or "").lower() if isinstance(msg, dict) else ""

    if role in {"system", "tool", "function"} or msg_role in {"system", "tool", "function"}:
        return None
    if source in {"system", "system_sdk", "tool"}:
        return None

    resolved_role = ""
    if role in _USER_ROLES or msg_role in _USER_ROLES or source in {"user", "user_explicit"} or etype == "user_input":
        resolved_role = "user"
    elif (
        role in _ASSISTANT_ROLES
        or msg_role in _ASSISTANT_ROLES
        or source == "model"
        or etype in {"assistant", "model", "model_response", "assistant_message", "planner_response"}
    ):
        resolved_role = "assistant"
    else:
        return None

    for candidate in (
        entry.get("content"),
        msg.get("content") if isinstance(msg, dict) else None,
        msg.get("text") if isinstance(msg, dict) else None,
        msg.get("parts") if isinstance(msg, dict) else None,
        entry.get("text"),
        entry.get("response"),
        entry.get("output"),
        entry.get("parts"),
    ):
        text = _extract_value_text(candidate)
        if text:
            return resolved_role, text
    return None


def read_conversation_transcript(
    conversation_id: str,
    turns: int = 4,
    max_chars: int = 2500,
    *,
    app_data_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Read the latest user/assistant turns from a conversation transcript."""
    cid = _validate_conversation_id(conversation_id)

    data_root = Path(app_data_dir) if app_data_dir is not None else default_app_data_dir()
    log_dir = data_root / "brain" / cid / ".system_generated" / "logs"
    compact_path = log_dir / "transcript.jsonl"
    full_path = log_dir / "transcript_full.jsonl"

    if not compact_path.is_file():
        return {
            "ok": True,
            "conversation_id": cid,
            "found": False,
            "messages": [],
            "latest_reply": "",
        }

    lines = compact_path.read_text(encoding="utf-8", errors="replace").splitlines()
    full_lines: list[str] | None = None
    extracted: list[dict[str, str]] = []
    limit_turns = max(1, min(int(turns), 20))
    char_limit = max(200, min(int(max_chars), 12000))

    for idx in range(len(lines) - 1, -1, -1):
        raw = lines[idx].strip()
        if not raw:
            continue
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue

        if entry.get("truncated_fields"):
            if full_lines is None:
                full_lines = (
                    full_path.read_text(encoding="utf-8", errors="replace").splitlines()
                    if full_path.is_file()
                    else []
                )
            if idx < len(full_lines):
                try:
                    loaded = json.loads(full_lines[idx])
                    if isinstance(loaded, dict):
                        entry = loaded
                except json.JSONDecodeError:
                    pass

        parsed = _parse_transcript_entry(entry)
        if parsed is None:
            continue
        role, text = parsed
        if len(text) > char_limit:
            text = text[:char_limit] + "\n...[已截断]"
        extracted.append({"role": role, "text": text})
        if len(extracted) >= limit_turns:
            break

    extracted.reverse()
    latest_reply = ""
    for msg in reversed(extracted):
        if msg["role"] == "assistant":
            latest_reply = msg["text"]
            break

    return {
        "ok": True,
        "conversation_id": cid,
        "found": True,
        "messages": extracted,
        "latest_reply": latest_reply,
    }


def _run_agentapi_sync(args: list[str], cwd: str | None = None, timeout: float = 30.0) -> tuple[str, str]:
    client = AgyClient(agentapi_bin=os.environ.get("AGENTAPI_BIN", "agentapi").strip() or "agentapi")
    try:
        cmd = client._resolve_command(args)  # noqa: SLF001
    except AgyClientError as exc:
        raise WorkspaceManagerError(str(exc)) from exc
    try:
        completed = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except OSError as exc:
        raise WorkspaceManagerError(f"Failed to execute agentapi: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise WorkspaceManagerError(f"agentapi timed out after {timeout}s") from exc

    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or f"exit {completed.returncode}"
        raise WorkspaceManagerError(f"agentapi {args[0]} failed: {detail}")
    return completed.stdout, completed.stderr


def create_conversation(
    workspace: str,
    *,
    prompt: str = "",
    title: str = "",
    model: str = "",
    complexity: str = "",
    tags: list[str] | None = None,
    projects_dir: str | Path | None = None,
    ls_address: str = "",
    csrf_token: str = "",
    watch: bool = True,
    qq_key: str = "",
    auto_relay: bool = True,
    auto_wake: bool = False,
    ipc_path: str | Path | None = None,
) -> dict[str, Any]:
    """Create a new conversation inside a target Antigravity workspace."""
    ws = find_workspace(workspace, projects_dir=projects_dir)
    target_folder = ws["primary_folder"] if ws else normalize_workspace_path(
        os.path.expandvars(os.path.expanduser(workspace))
    )
    project_id = ws["project_id"] if ws else ""
    if not project_id and (not target_folder or not os.path.isdir(target_folder)):
        raise WorkspaceManagerError(f"Target workspace not found: {workspace}")

    chosen_model = recommend_model_for_task(
        explicit_model=model,
        complexity=complexity,
        workspace_path=target_folder,
    )

    addr = ls_address.strip() or _ls_connection_info()[0]
    csrf = csrf_token.strip() or _ls_connection_info()[1]

    result: dict[str, Any]
    if addr and csrf and project_id:
        body: dict[str, Any] = {"projectId": project_id}
        if title.strip():
            body["title"] = title.strip()
        if chosen_model:
            body["model"] = chosen_model
        if tags:
            body["tags"] = [str(tag) for tag in tags if str(tag).strip()]
        if prompt.strip():
            body["prompt"] = [{"text": prompt.strip()}]
        resp = _call_conversation_service(
            "CreateConversation",
            body,
            ls_address=addr,
            csrf_token=csrf,
        )
        conv = resp.get("conversation") if isinstance(resp.get("conversation"), dict) else resp
        cid = str(conv.get("id") or "").strip()
        if not cid:
            raise WorkspaceManagerError(f"CreateConversation did not return an ID: {resp}")
        result = {
            "ok": True,
            "conversation_id": cid,
            "project_id": project_id,
            "workspace_name": ws["name"] if ws else Path(target_folder).name,
            "workspace_folder": target_folder,
            "model": chosen_model or "default",
            "model_display": format_model_display(chosen_model),
            "title": title.strip(),
            "via": "conversation_service",
        }
    else:
        if not prompt.strip():
            raise WorkspaceManagerError(
                "Creating a conversation via agentapi fallback requires a non-empty prompt."
            )
        args = ["new-conversation"]
        if chosen_model:
            args.append(f"--model={chosen_model}")
        if title.strip():
            args.append(f"--title={title.strip()}")
        args.extend(["--", prompt.strip()])
        cwd = target_folder if target_folder and os.path.isdir(target_folder) else None
        stdout, stderr = _run_agentapi_sync(args, cwd=cwd)
        cid = parse_conversation_id(stdout, stderr)
        if not cid:
            raise WorkspaceManagerError(f"Could not parse conversation ID: {stdout!r}")
        result = {
            "ok": True,
            "conversation_id": cid,
            "project_id": project_id,
            "workspace_name": ws["name"] if ws else (Path(target_folder).name if target_folder else ""),
            "workspace_folder": target_folder,
            "model": chosen_model or "default",
            "model_display": format_model_display(chosen_model),
            "title": title.strip(),
            "via": "agentapi",
        }

    if watch:
        watch_resp = notify_bridge_watch_task(
            result["conversation_id"],
            qq_key=qq_key,
            workspace_path=result["workspace_folder"],
            workspace_name=result["workspace_name"],
            title=result["title"] or result["conversation_id"][:8],
            auto_relay=auto_relay,
            auto_wake=auto_wake,
            ipc_path=ipc_path,
        )
        result["watched"] = bool(watch_resp.get("ok"))
        if watch_resp.get("task"):
            result["task_id"] = watch_resp["task"].get("id")
    else:
        result["watched"] = False
    return result


def _is_cross_project_denied_error(exc_or_msg: Exception | str) -> bool:
    text = str(exc_or_msg).lower()
    return any(
        marker in text
        for marker in (
            "permissiondenied",
            "permission_denied",
            "source project_id does not match target project_id",
            "cross_project_denied",
        )
    )


def send_conversation_message(
    conversation_id: str,
    content: str,
    *,
    model: str = "",
    as_user: bool = False,
    title: str = "",
    watch: bool = True,
    qq_key: str = "",
    workspace_path: str = "",
    workspace_name: str = "",
    auto_relay: bool = True,
    auto_wake: bool | None = None,
    allow_sidecar_proxy: bool = True,
    ipc_path: str | Path | None = None,
) -> dict[str, Any]:
    """Send a message to an existing Antigravity conversation."""
    cid = _validate_conversation_id(conversation_id)
    body = (content or "").strip()
    if not body:
        raise WorkspaceManagerError("Message content cannot be empty.")

    args = ["send-message"]
    if title.strip():
        args.append(f"--title={title.strip()}")
    if as_user:
        args.append("--as-user")
        resolved_model = normalize_model_name(model)
        if resolved_model:
            args.append(f"--model={resolved_model}")
    args.extend(["--", cid, body])
    try:
        _run_agentapi_sync(args)
    except WorkspaceManagerError as exc:
        if not _is_cross_project_denied_error(exc):
            raise
        if allow_sidecar_proxy:
            proxy_resp = notify_bridge_send_conversation(
                cid,
                body,
                model=model,
                title=title,
                watch=watch,
                qq_key=qq_key,
                workspace_path=workspace_path,
                workspace_name=workspace_name,
                auto_relay=auto_relay,
                auto_wake=auto_wake,
                ipc_path=ipc_path,
            )
            if proxy_resp.get("ok"):
                return {
                    "ok": True,
                    "conversation_id": cid,
                    "as_user": True,
                    "via": str(proxy_resp.get("via") or "sidecar_ipc"),
                    "watched": bool(proxy_resp.get("watched", watch)),
                    **({"task_id": proxy_resp["task_id"]} if "task_id" in proxy_resp else {}),
                }
            return {
                "ok": False,
                "error_code": "cross_project_denied",
                "conversation_id": cid,
                "error": str(exc),
                "sidecar_proxy_error": str(proxy_resp.get("error") or ""),
                "hint": (
                    "跨工作区 agentapi send-message 被拒绝；已尝试通过 qq-bridge Sidecar "
                    "--as-user IPC 代理但未成功。可确认插件已重启加载最新接口，或改用 "
                    "create-conv 新建目标工作区会话接力。"
                ),
            }
        return {
            "ok": False,
            "error_code": "cross_project_denied",
            "conversation_id": cid,
            "error": str(exc),
            "hint": "跨工作区 agentapi send-message 被拒绝，可改用 Sidecar 代理或 create-conv 接力。",
        }

    result: dict[str, Any] = {
        "ok": True,
        "conversation_id": cid,
        "as_user": bool(as_user),
        "via": "agentapi",
    }
    if watch:
        watch_resp = notify_bridge_watch_task(
            cid,
            qq_key=qq_key,
            workspace_path=workspace_path,
            workspace_name=workspace_name,
            title=title.strip(),
            auto_relay=auto_relay,
            auto_wake=auto_wake,
            ipc_path=ipc_path,
        )
        result["watched"] = bool(watch_resp.get("ok"))
        if watch_resp.get("task"):
            result["task_id"] = watch_resp["task"].get("id")
    else:
        result["watched"] = False
    return result


def update_conversation(
    conversation_id: str,
    *,
    title: str | None = None,
    archived: bool | None = None,
    pinned: bool | None = None,
    starred: bool | None = None,
    tags: list[str] | None = None,
    ls_address: str = "",
    csrf_token: str = "",
) -> dict[str, Any]:
    """Update annotations on an Antigravity conversation (rename/archive/pin/star/tags)."""
    cid = _validate_conversation_id(conversation_id)
    annotations: dict[str, Any] = {}
    if title is not None:
        annotations["title"] = title
    if archived is not None:
        annotations["archived"] = bool(archived)
    if pinned is not None:
        annotations["pinned"] = bool(pinned)
    if starred is not None:
        annotations["starred"] = bool(starred)
    if tags is not None:
        annotations["tags"] = [str(t) for t in tags]
    if not annotations:
        raise WorkspaceManagerError("At least one annotation field must be provided.")

    resp = _call_conversation_service(
        "UpdateConversation",
        {"conversationId": cid, "annotations": annotations},
        ls_address=ls_address,
        csrf_token=csrf_token,
    )
    return {"ok": True, "conversation_id": cid, "updated": annotations, "response": resp}


def delete_conversation(
    conversation_id: str,
    *,
    confirm: bool = False,
    ls_address: str = "",
    csrf_token: str = "",
) -> dict[str, Any]:
    """Permanently delete a conversation; requires explicit ``confirm=True``."""
    cid = _validate_conversation_id(conversation_id)
    if not confirm:
        return {
            "ok": False,
            "requires_confirmation": True,
            "action": "delete_conversation",
            "conversation_id": cid,
            "message": f"永久删除会话不可恢复，执行前需要用户确认：{cid}",
        }

    _call_conversation_service(
        "DeleteConversation",
        {"conversationId": cid},
        ls_address=ls_address,
        csrf_token=csrf_token,
    )
    return {"ok": True, "deleted_conversation_id": cid}


def format_workspaces_summary(
    workspaces: list[dict[str, Any]],
    conversations: list[dict[str, Any]] | None = None,
    *,
    query: str = "",
) -> str:
    """Format a compact QQ-friendly summary of workspaces or a single workspace's conversations."""
    if query:
        if not workspaces:
            return f"未找到匹配的工作区：{query}\n发送 /ws 查看全部工作区。"
        ws = workspaces[0]
        lines = [
            f"工作区：{ws['name']}",
            f"目录：{ws['primary_folder'] or '(未绑定目录)'}",
            f"项目ID：{ws['project_id']}",
        ]
        if ws.get("pinned_model_display"):
            lines.append(f"锁定模型：{ws['pinned_model_display']}")
        convs = conversations or []
        if not convs:
            lines.append("最近会话：暂无记录")
        else:
            lines.append(f"最近会话（{len(convs)} 条）：")
            for idx, conv in enumerate(convs[:8], start=1):
                state_tag = "运行中" if conv.get("run_state") == "RUN_STATE_RUNNING" else "空闲"
                short_id = conv["conversation_id"][:8]
                lines.append(f"{idx}. [{state_tag}] {conv['title']} ({short_id})")
        lines.append("\n提示：可直接用自然语言让我读取进展、向某会话发消息、新建/归档/删除会话或读写该工作区文件。")
        return "\n".join(lines)

    if not workspaces:
        return "当前未发现已注册的 Antigravity 工作区。"

    lines = [f"本机已发现 {len(workspaces)} 个 Antigravity 工作区："]
    for idx, ws in enumerate(workspaces[:20], start=1):
        folder = ws["primary_folder"] or "(无本地目录)"
        suffix = f" [锁定:{ws['pinned_model_display']}]" if ws.get("pinned_model_display") else ""
        lines.append(f"{idx}. {ws['name']}{suffix}\n   {folder}")
    if len(workspaces) > 20:
        lines.append(f"... 共 {len(workspaces)} 个，仅展示前 20 个。")
    lines.append("\n用法：发送 /ws <工作区名> 查看该工作区最近会话；或直接用自然语言让我跨区操作文件与会话。")
    return "\n".join(lines)


def _parse_bool_flag(raw: str | None) -> bool | None:
    if raw is None:
        return None
    low = raw.strip().lower()
    if low in {"1", "true", "yes", "on"}:
        return True
    if low in {"0", "false", "no", "off"}:
        return False
    raise WorkspaceManagerError(f"Invalid boolean value: {raw!r}")


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="workspace_manager",
        description="Cross-workspace file & Antigravity conversation manager",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("workspaces", help="List registered Antigravity workspaces")

    p_root = sub.add_parser("projects-root", help="Show the resolved parent folder for new projects")
    p_root.add_argument("--default-workspace", default="")

    p_new_proj = sub.add_parser(
        "create-project",
        help="Create an empty project folder, register its Antigravity workspace, and optionally start the first task conversation",
    )
    p_new_proj.add_argument("--name", required=True, help="Project / workspace name")
    p_new_proj.add_argument("--parent-dir", default="", help="Parent directory (defaults to resolved projects root)")
    p_new_proj.add_argument("--default-workspace", default="", help="Optional reference workspace for inferring parent dir")
    p_new_proj.add_argument("--prompt", default="", help="Optional initial task prompt to start immediately")
    p_new_proj.add_argument("--title", default="", help="Optional initial conversation title")
    p_new_proj.add_argument("--model", default="", help="Optional model for initial conversation")
    p_new_proj.add_argument("--complexity", default="", help="Optional complexity tier (low|medium|high)")
    p_new_proj.add_argument("--pin-model", default="", help="Optional model to pin in .agy-qqbot.json")
    p_new_proj.add_argument("--no-watch", action="store_true", help="Do not register initial conversation in watched_tasks")
    p_new_proj.add_argument("--no-relay", action="store_true", help="Do not buffer handoff into primary session")
    p_new_proj.add_argument("--auto-wake", action="store_true", help="Silently auto-wake primary session when task completes")
    p_new_proj.add_argument("--qq-key", default="", help="Optional target QQ session key")
    p_new_proj.add_argument("--no-official-rpc", action="store_true", help="Skip official ProjectService RPC probe")

    p_convs = sub.add_parser("convs", help="List conversations")
    p_convs.add_argument("--workspace", default="", help="Filter by workspace name/id/path")
    p_convs.add_argument("--project-id", default="", help="Filter by project ID")
    p_convs.add_argument("--limit", type=int, default=15)
    p_convs.add_argument("--include-archived", action="store_true")

    p_read_conv = sub.add_parser("read-conv", help="Read recent turns from a conversation transcript")
    p_read_conv.add_argument("conversation_id")
    p_read_conv.add_argument("--turns", type=int, default=4)
    p_read_conv.add_argument("--max-chars", type=int, default=2500)

    p_create = sub.add_parser("create-conv", help="Create a new conversation in a workspace")
    p_create.add_argument("--workspace", required=True)
    p_create.add_argument("--title", default="")
    p_create.add_argument("--model", default="")
    p_create.add_argument("--complexity", default="")
    p_create.add_argument("--prompt", default="")
    p_create.add_argument("--tags", default="", help="Comma-separated tags")
    p_create.add_argument("--no-watch", action="store_true", help="Do not register in watched_tasks")
    p_create.add_argument("--no-relay", action="store_true", help="Do not buffer handoff into primary session")
    p_create.add_argument("--auto-wake", action="store_true", help="Silently auto-wake primary session when task completes")
    p_create.add_argument("--qq-key", default="", help="Optional target QQ session key")

    p_send = sub.add_parser("send-conv", help="Send a message to an existing conversation")
    p_send.add_argument("conversation_id")
    p_send.add_argument("--content", required=True)
    p_send.add_argument("--model", default="")
    p_send.add_argument("--title", default="")
    p_send.add_argument("--as-user", action="store_true")
    p_send.add_argument("--no-watch", action="store_true", help="Do not register in watched_tasks")
    p_send.add_argument("--no-relay", action="store_true", help="Do not buffer handoff into primary session")
    p_send.add_argument("--auto-wake", action="store_true", help="Silently auto-wake primary session when task completes")
    p_send.add_argument("--no-sidecar-proxy", action="store_true", help="Do not fallback to qq-bridge sidecar --as-user IPC proxy on PermissionDenied")
    p_send.add_argument("--qq-key", default="", help="Optional target QQ session key")

    p_tasks = sub.add_parser("tasks", help="List cross-workspace watched tasks from QQ bridge")
    p_tasks.add_argument("--status", default="", help="Optional status filter (running/completed/failed)")

    p_watch = sub.add_parser("watch-task", help="Register a conversation in QQ bridge watched_tasks")
    p_watch.add_argument("conversation_id")
    p_watch.add_argument("--workspace", default="")
    p_watch.add_argument("--title", default="")
    p_watch.add_argument("--qq-key", default="")
    p_watch.add_argument("--no-relay", action="store_true")
    p_watch.add_argument("--auto-wake", action="store_true", help="Silently auto-wake primary session when task completes")

    p_unwatch = sub.add_parser("unwatch-task", help="Remove a task from QQ bridge watched_tasks")
    p_unwatch.add_argument("ref")

    p_send_file = sub.add_parser(
        "send-file",
        help="Send a local file or image (<=5MB Base64) to QQ via the running bridge sidecar",
    )
    p_send_file.add_argument("path", help="Local file path to send")
    p_send_file.add_argument("--qq-key", default="", help="Optional target QQ session key (defaults to latest C2C)")
    p_send_file.add_argument(
        "--type",
        dest="file_type",
        choices=("auto", "image", "file"),
        default="auto",
        help="Media type override (default: auto)",
    )
    p_send_file.add_argument("--caption", default="", help="Optional plain-text caption sent after the file")
    p_send_file.add_argument("--file-name", default="", help="Optional display filename override")

    p_upd = sub.add_parser("update-conv", help="Update conversation annotations")
    p_upd.add_argument("conversation_id")
    p_upd.add_argument("--title", default=None)
    p_upd.add_argument("--archived", default=None)
    p_upd.add_argument("--pinned", default=None)
    p_upd.add_argument("--starred", default=None)

    p_del = sub.add_parser("delete-conv", help="Delete a conversation permanently")
    p_del.add_argument("conversation_id")
    p_del.add_argument("--confirm", action="store_true")

    p_ls = sub.add_parser("ls", help="List files inside a workspace")
    p_ls.add_argument("--workspace", required=True)
    p_ls.add_argument("--path", default="")
    p_ls.add_argument("--depth", type=int, default=2)
    p_ls.add_argument("--limit", type=int, default=120)

    p_rf = sub.add_parser("read-file", help="Read a text file inside a workspace")
    p_rf.add_argument("--workspace", required=True)
    p_rf.add_argument("--path", required=True)
    p_rf.add_argument("--max-bytes", type=int, default=32768)

    p_mkdir = sub.add_parser("mkdir", help="Create a directory inside a workspace")
    p_mkdir.add_argument("--workspace", required=True)
    p_mkdir.add_argument("--path", required=True)

    p_wf = sub.add_parser("write-file", help="Write a text file inside a workspace")
    p_wf.add_argument("--workspace", required=True)
    p_wf.add_argument("--path", required=True)
    p_wf.add_argument("--content", default=None)
    p_wf.add_argument("--stdin", action="store_true")
    p_wf.add_argument("--confirm", action="store_true")

    p_mv = sub.add_parser("move-path", help="Move or rename a path within or across workspaces")
    p_mv.add_argument("--src-workspace", required=True)
    p_mv.add_argument("--src-path", required=True)
    p_mv.add_argument("--dst-workspace", required=True)
    p_mv.add_argument("--dst-path", required=True)
    p_mv.add_argument("--confirm", action="store_true")

    p_dp = sub.add_parser("delete-path", help="Delete a file or directory inside a workspace")
    p_dp.add_argument("--workspace", required=True)
    p_dp.add_argument("--path", required=True)
    p_dp.add_argument("--confirm", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_cli_parser()
    args = parser.parse_args(argv)
    try:
        if args.cmd == "workspaces":
            result: Any = {"ok": True, "workspaces": list_workspaces()}
        elif args.cmd == "projects-root":
            root_path = resolve_projects_root(args.default_workspace)
            result = {"ok": bool(root_path), "projects_root": root_path}
        elif args.cmd == "create-project":
            result = create_project(
                args.name,
                parent_dir=args.parent_dir,
                default_workspace=args.default_workspace,
                prompt=args.prompt,
                title=args.title,
                model=args.model,
                complexity=args.complexity,
                pin_model=args.pin_model,
                watch=not args.no_watch,
                qq_key=args.qq_key,
                auto_relay=not args.no_relay,
                auto_wake=bool(args.auto_wake),
                prefer_official=not args.no_official_rpc,
            )
        elif args.cmd == "convs":
            result = {
                "ok": True,
                "conversations": list_conversations(
                    workspace=args.workspace,
                    project_id=args.project_id,
                    limit=args.limit,
                    include_archived=args.include_archived,
                ),
            }
        elif args.cmd == "read-conv":
            result = read_conversation_transcript(
                args.conversation_id,
                turns=args.turns,
                max_chars=args.max_chars,
            )
        elif args.cmd == "create-conv":
            tags = [t.strip() for t in args.tags.split(",") if t.strip()] if args.tags else None
            result = create_conversation(
                args.workspace,
                prompt=args.prompt,
                title=args.title,
                model=args.model,
                complexity=args.complexity,
                tags=tags,
                watch=not args.no_watch,
                qq_key=args.qq_key,
                auto_relay=not args.no_relay,
                auto_wake=bool(args.auto_wake),
            )
        elif args.cmd == "send-conv":
            result = send_conversation_message(
                args.conversation_id,
                args.content,
                model=args.model,
                as_user=args.as_user,
                title=args.title,
                watch=not args.no_watch,
                qq_key=args.qq_key,
                auto_relay=not args.no_relay,
                auto_wake=True if args.auto_wake else None,
                allow_sidecar_proxy=not args.no_sidecar_proxy,
            )
        elif args.cmd == "tasks":
            result = list_bridge_watched_tasks(status=args.status)
        elif args.cmd == "watch-task":
            ws_info = find_workspace(args.workspace) if args.workspace else None
            result = notify_bridge_watch_task(
                args.conversation_id,
                qq_key=args.qq_key,
                workspace_path=ws_info["primary_folder"] if ws_info else args.workspace,
                workspace_name=ws_info["name"] if ws_info else "",
                title=args.title,
                auto_relay=not args.no_relay,
                auto_wake=True if args.auto_wake else None,
            )
        elif args.cmd == "unwatch-task":
            result = notify_bridge_unwatch_task(args.ref)
        elif args.cmd == "send-file":
            result = notify_bridge_send_file(
                args.path,
                qq_key=args.qq_key,
                file_type=args.file_type,
                caption=args.caption,
                file_name=args.file_name,
            )
        elif args.cmd == "update-conv":
            result = update_conversation(
                args.conversation_id,
                title=args.title,
                archived=_parse_bool_flag(args.archived),
                pinned=_parse_bool_flag(args.pinned),
                starred=_parse_bool_flag(args.starred),
            )
        elif args.cmd == "delete-conv":
            result = delete_conversation(args.conversation_id, confirm=args.confirm)
        elif args.cmd == "ls":
            result = list_workspace_files(
                args.workspace,
                rel_path=args.path,
                max_depth=args.depth,
                max_entries=args.limit,
            )
        elif args.cmd == "read-file":
            result = read_workspace_file(args.workspace, args.path, max_bytes=args.max_bytes)
        elif args.cmd == "mkdir":
            result = make_workspace_dir(args.workspace, args.path)
        elif args.cmd == "write-file":
            body = sys.stdin.read() if args.stdin else (args.content or "")
            result = write_workspace_file(
                args.workspace,
                args.path,
                body,
                confirm_overwrite=args.confirm,
            )
        elif args.cmd == "move-path":
            result = move_workspace_path(
                args.src_workspace,
                args.src_path,
                args.dst_workspace,
                args.dst_path,
                confirm_overwrite=args.confirm,
            )
        elif args.cmd == "delete-path":
            result = delete_workspace_path(args.workspace, args.path, confirm=args.confirm)
        else:
            raise WorkspaceManagerError(f"Unknown command: {args.cmd}")
    except WorkspaceManagerError as exc:
        sys.stdout.write(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2) + "\n")
        return 1

    sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
