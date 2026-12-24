"""Download, sanitize, clean up, and format QQ message attachments."""

from __future__ import annotations

import asyncio
import ipaddress
import mimetypes
import re
import secrets
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import unquote, urlsplit

UPLOAD_DIR_NAME = ".qq_uploads"
DEFAULT_MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024  # 20 MB
DEFAULT_CLEANUP_MAX_AGE_SECONDS = 7 * 24 * 3600  # 7 days
DEFAULT_CLEANUP_MAX_FILES = 200

_CHUNK_SIZE = 64 * 1024
_MAX_FILENAME_LEN = 80
_INVALID_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_PROMPT_CONTROL_CHARS_RE = re.compile(r"[\r\n\x00-\x1f\x7f]+")
_DANGEROUS_EXTENSIONS = frozenset(
    {
        ".exe",
        ".bat",
        ".cmd",
        ".ps1",
        ".psm1",
        ".psd1",
        ".vbs",
        ".vbe",
        ".js",
        ".jse",
        ".wsf",
        ".wsh",
        ".hta",
        ".msi",
        ".msp",
        ".scr",
        ".lnk",
        ".reg",
        ".com",
        ".pif",
        ".dll",
        ".sys",
        ".cpl",
        ".sh",
    }
)
_CONTENT_TYPE_EXT_MAP: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "application/pdf": ".pdf",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "application/json": ".json",
}

FetcherFn = Callable[["AttachmentMeta", Path, int], Awaitable[int]]


@dataclass(frozen=True)
class AttachmentMeta:
    """Normalized metadata extracted from a QQ attachment payload."""

    url: str
    filename: str = ""
    content_type: str = ""
    size: int = 0
    width: int = 0
    height: int = 0


@dataclass(frozen=True)
class DownloadedAttachment:
    """Metadata for an attachment saved locally on disk."""

    local_path: str
    original_name: str
    content_type: str
    size: int
    width: int = 0
    height: int = 0


@dataclass(frozen=True)
class AttachmentResult:
    """Result bundle produced by downloading a message's attachments."""

    downloaded: list[DownloadedAttachment]
    errors: list[str]


def _safe_int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


def _get_field(obj: Any, key: str, default: Any = "") -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _normalize_url(raw_url: Any) -> str:
    url = str(raw_url or "").strip()
    if not url:
        return ""
    if url.startswith("//"):
        url = f"https:{url}"
    lower = url.lower()
    if not (lower.startswith("http://") or lower.startswith("https://")):
        return ""
    return url


def extract_attachments(raw_attachments: Any) -> list[AttachmentMeta]:
    """Extract normalized HTTP(S) attachments from botpy objects or dicts."""
    if not raw_attachments:
        return []

    result: list[AttachmentMeta] = []
    for item in raw_attachments:
        if item is None:
            continue
        url = _normalize_url(_get_field(item, "url", ""))
        if not url:
            continue
        filename = str(_get_field(item, "filename", "") or "").strip()
        content_type = str(_get_field(item, "content_type", "") or "").strip()
        size = _safe_int(_get_field(item, "size", 0))
        width = _safe_int(_get_field(item, "width", 0))
        height = _safe_int(_get_field(item, "height", 0))
        result.append(
            AttachmentMeta(
                url=url,
                filename=filename,
                content_type=content_type,
                size=size,
                width=width,
                height=height,
            )
        )
    return result


def resolve_upload_dir(workspace_path: str, data_dir: Path | None = None) -> Path:
    """Resolve the local directory where downloaded QQ attachments are stored."""
    raw_ws = (workspace_path or "").strip()
    if raw_ws:
        ws_path = Path(raw_ws)
        if ws_path.is_dir():
            return ws_path / UPLOAD_DIR_NAME
    if data_dir is not None:
        return Path(data_dir) / "uploads"
    return Path.cwd() / UPLOAD_DIR_NAME


def _guess_extension(content_type: str = "", url: str = "") -> str:
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    if mime in _CONTENT_TYPE_EXT_MAP:
        return _CONTENT_TYPE_EXT_MAP[mime]
    if mime:
        guessed = mimetypes.guess_extension(mime) or ""
        if guessed:
            return guessed
    if url:
        url_path = unquote(urlsplit(url).path or "")
        basename = url_path.rsplit("/", 1)[-1]
        if "." in basename:
            suffix = "." + basename.rsplit(".", 1)[-1]
            cleaned = _INVALID_FILENAME_CHARS_RE.sub("", suffix).strip(". ")
            if cleaned and len(cleaned) <= 12:
                return f".{cleaned.lower()}"
    return ""


def _is_disallowed_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if ``addr`` targets a loopback, private, link-local, or special range."""
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return (
        addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_unspecified
        or addr.is_multicast
        or addr.is_reserved
    )


async def _validate_download_url(
    url: str,
    *,
    resolver: Callable[[str, int], Awaitable[list[str]]] | None = None,
) -> None:
    """Validate that ``url`` is an HTTP(S) URL resolving strictly to public IP addresses."""
    parsed = urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise ValueError("仅允许 http/https 协议下载附件")
    hostname = (parsed.hostname or "").strip()
    if not hostname:
        raise ValueError("附件 URL 缺少有效主机名")

    try:
        literal_ip = ipaddress.ip_address(hostname)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_disallowed_ip(literal_ip):
            raise ValueError(f"已拦截非公网附件地址：{hostname}")
        return

    port = parsed.port or (443 if scheme == "https" else 80)
    if resolver is not None:
        resolved_ips = await resolver(hostname, port)
    else:
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ValueError(f"附件域名解析失败：{hostname}") from exc
        resolved_ips = []
        for info in infos:
            sockaddr = info[4]
            if sockaddr and sockaddr[0]:
                resolved_ips.append(str(sockaddr[0]))

    if not resolved_ips:
        raise ValueError(f"附件域名未解析到有效地址：{hostname}")

    for raw_ip in resolved_ips:
        clean_ip = raw_ip.split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(clean_ip)
        except ValueError as exc:
            raise ValueError(f"附件域名解析返回无效 IP：{raw_ip}") from exc
        if _is_disallowed_ip(ip_obj):
            raise ValueError(f"已拦截解析至非公网地址的附件域名：{hostname}")


def _clean_prompt_field(value: str) -> str:
    """Collapse newlines and control characters before embedding untrusted text in prompts."""
    cleaned = _PROMPT_CONTROL_CHARS_RE.sub(" ", str(value or ""))
    return re.sub(r"\s+", " ", cleaned).strip()


def sanitize_filename(filename: str, content_type: str = "", url: str = "") -> str:
    """Produce a safe Windows-compatible filename with extension and max length 80."""
    raw = (filename or "").strip()
    # Strip any directory components or traversal segments.
    raw = raw.replace("\\", "/")
    parts = [part for part in raw.split("/") if part and part not in {".", ".."}]
    base = parts[-1] if parts else ""
    base = _INVALID_FILENAME_CHARS_RE.sub("_", base).strip(". ")

    if "." in base:
        stem, ext_body = base.rsplit(".", 1)
        stem = stem.strip(". ")
        ext = f".{ext_body.strip('. ')}" if ext_body.strip(". ") else ""
    else:
        stem = base
        ext = ""

    if not ext:
        ext = _guess_extension(content_type=content_type, url=url)

    if ext.lower() in _DANGEROUS_EXTENSIONS:
        ext = f"{ext}.txt"

    if not stem:
        stem = "attachment"

    if len(ext) >= _MAX_FILENAME_LEN:
        ext = ext[:16]

    max_stem_len = _MAX_FILENAME_LEN - len(ext)
    if len(stem) > max_stem_len:
        stem = stem[:max_stem_len].rstrip(". ") or "attachment"

    return f"{stem}{ext}"


def cleanup_old_uploads(
    upload_dir: Path,
    max_age_seconds: float = DEFAULT_CLEANUP_MAX_AGE_SECONDS,
    max_files: int = DEFAULT_CLEANUP_MAX_FILES,
    now: float | None = None,
) -> int:
    """Delete expired or excess regular files directly inside ``upload_dir``."""
    target_dir = Path(upload_dir)
    if not target_dir.is_dir():
        return 0

    current_time = time.time() if now is None else float(now)
    files: list[tuple[float, Path]] = []
    removed = 0

    try:
        entries = list(target_dir.iterdir())
    except OSError:
        return 0

    for entry in entries:
        try:
            if not entry.is_file():
                continue
            mtime = entry.stat().st_mtime
        except OSError:
            continue

        if current_time - mtime > max_age_seconds:
            try:
                entry.unlink()
                removed += 1
            except OSError:
                continue
        else:
            files.append((mtime, entry))

    files.sort(key=lambda item: item[0], reverse=True)
    for _mtime, entry in files[max(0, int(max_files)) :]:
        try:
            entry.unlink()
            removed += 1
        except OSError:
            continue

    return removed


def format_human_size(num_bytes: int) -> str:
    """Format a byte count as B, KB, or MB."""
    size = max(0, int(num_bytes))
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


async def _default_fetch(
    meta: AttachmentMeta,
    dest_path: Path,
    max_bytes: int,
    timeout_seconds: float,
) -> int:
    import aiohttp

    await _validate_download_url(meta.url)

    part_path = dest_path.with_name(f"{dest_path.name}.part")
    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    total = 0
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(meta.url, allow_redirects=False) as resp:
                if 300 <= resp.status < 400:
                    raise ValueError(f"已拦截附件重定向响应（HTTP {resp.status}）")
                if resp.status != 200:
                    raise RuntimeError(f"HTTP 状态码 {resp.status}")
                content_length = resp.content_length
                if content_length is not None and content_length > max_bytes:
                    limit_mb = max_bytes / (1024 * 1024)
                    raise ValueError(f"文件大小超过上限（{limit_mb:.1f} MB）")

                with part_path.open("wb") as fh:
                    async for chunk in resp.content.iter_chunked(_CHUNK_SIZE):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > max_bytes:
                            limit_mb = max_bytes / (1024 * 1024)
                            raise ValueError(f"文件下载超过上限（{limit_mb:.1f} MB）")
                        fh.write(chunk)

        part_path.replace(dest_path)
        return total
    except BaseException:
        try:
            if part_path.exists():
                part_path.unlink()
        except OSError:
            pass
        raise


async def download_attachments(
    attachments: list[AttachmentMeta],
    upload_dir: Path,
    *,
    max_bytes: int = DEFAULT_MAX_ATTACHMENT_BYTES,
    timeout_seconds: float = 30.0,
    cleanup: bool = True,
    fetcher: FetcherFn | None = None,
) -> AttachmentResult:
    """Download a batch of attachments into ``upload_dir`` with size checks and cleanup."""
    if not attachments:
        return AttachmentResult(downloaded=[], errors=[])

    target_dir = Path(upload_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    if cleanup:
        cleanup_old_uploads(target_dir)

    downloaded: list[DownloadedAttachment] = []
    errors: list[str] = []
    limit_mb = max_bytes / (1024 * 1024)

    for meta in attachments:
        safe_name = sanitize_filename(
            meta.filename,
            content_type=meta.content_type,
            url=meta.url,
        )
        display_name = meta.filename or safe_name

        if meta.size > 0 and meta.size > max_bytes:
            errors.append(
                f"{display_name}：文件大小（{format_human_size(meta.size)}）超过上限（{limit_mb:.1f} MB）"
            )
            continue

        unique_name = f"{time.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(3)}_{safe_name}"
        dest_path = target_dir / unique_name
        try:
            if fetcher is not None:
                written = int(await fetcher(meta, dest_path, max_bytes))
            else:
                written = await _default_fetch(meta, dest_path, max_bytes, timeout_seconds)
            downloaded.append(
                DownloadedAttachment(
                    local_path=str(dest_path),
                    original_name=display_name,
                    content_type=meta.content_type,
                    size=written if written > 0 else meta.size,
                    width=meta.width,
                    height=meta.height,
                )
            )
        except Exception as exc:  # noqa: BLE001
            try:
                if dest_path.exists():
                    dest_path.unlink()
            except OSError:
                pass
            errors.append(f"{display_name}：{exc}")

    return AttachmentResult(downloaded=downloaded, errors=errors)


def format_attachments_prompt(
    text: str,
    result: AttachmentResult,
    default_prompt: str,
) -> str:
    """Append downloaded attachment metadata and errors to the user message prompt."""
    if not result.downloaded and not result.errors:
        return text

    base = text.strip() if text and text.strip() else default_prompt
    sections = [base]

    if result.downloaded:
        lines = ["[用户发送的本地附件（已自动下载，可直接读取分析）]"]
        for att in result.downloaded:
            kind = "图片" if (att.content_type or "").lower().startswith("image/") else "文件"
            safe_orig = _clean_prompt_field(att.original_name) or "attachment"
            safe_type = _clean_prompt_field(att.content_type) or "未知"
            dim_part = f"，尺寸：{att.width}x{att.height}" if att.width > 0 and att.height > 0 else ""
            lines.append(
                f"- [{kind}] {att.local_path}"
                f"（原名：{safe_orig}，类型：{safe_type}，"
                f"大小：{format_human_size(att.size)}{dim_part}）"
            )
        sections.append("\n".join(lines))

    if result.errors:
        err_lines = ["[部分附件下载失败]"]
        for err in result.errors:
            err_lines.append(f"- {_clean_prompt_field(err)}")
        sections.append("\n".join(err_lines))

    return "\n\n".join(sections)
