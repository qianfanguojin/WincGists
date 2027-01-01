#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WincGists — GitHub Gist browser/editor page for Winc (code plugin).

This is a *code plugin* main process. It speaks Winc's Content-Length
framed JSON-RPC 2.0 protocol on stdin/stdout and uses only the Python
standard library, so it runs with the stock python on
PATH (or python3 on Unix).

State lives in this process.  A *page* (``wincgists``) is rendered with
``winc/render`` nodes; clicks come back as ``winc/click`` with the node's
``id``.  Gist files are materialised into a per-user local cache and then
opened in a normal Winc editor tab with ``winc/openFile``.  Saving back
is an explicit action: read the active editor text with ``winc/getEditor``
and PATCH it to the Gist.  GitHub login uses the OAuth 2.0 Device Flow so
the desktop process never needs a client secret.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timezone, tzinfo
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

PAGE_ID = "wincgists"
PLUGIN_NAME = "WincGists"
PLUGIN_VERSION = "0.3.3"
TOKEN_KEY = "githubToken"
API_BASE_KEY = "apiBase"
AUTO_SYNC_KEY = "autoSyncOnSave"
DEFAULT_API_BASE = "https://api.github.com"
REQUEST_TIMEOUT = 20.0
MAX_GISTS = 100
MAX_FILE_BYTES = 20 * 1024 * 1024
DETAIL_PREFETCH_WORKERS = 4
CACHE_META_NAME = ".wincgists.json"
UNSET = object()

# Public OAuth App identifier (not a secret).  It can be overridden for a
# fork or for tests without editing the source.
GITHUB_CLIENT_ID = "Ov23liPBdZqXvVBpMTeA"
OAUTH_SCOPE = "gist offline_access"
OAUTH_REFRESH_SKEW = 60
OAUTH_NETWORK_RETRIES = 3

TOKEN_HELP_URL = (
    "https://github.com/settings/tokens/new?"
    "scopes=gist&description=WincGists"
)

# Only these node-builder helpers are used.  Winc's node language is
# validated by the host and unknown fields merely fail that node, so all
# helpers emit only the fields documented for each type.
HELP_TEXT = (
    "WincGists 把 GitHub Gist 放进 Winc 侧栏。\n"
    "• 列表：刷新 / 搜索 / 新建 Gist。\n"
    "• 点一个 Gist 进入详情，可看到它的所有文件。\n"
    "• 点击文件卡片会把文件写到本地缓存并在 Winc 编辑器中打开。\n"
    "• 在编辑器里编辑后按 Ctrl+S 保存，会自动同步回 GitHub；"
    "也可回到 WincGists 点「立即同步 / 重试同步」。"
)

# state -> (label, text tone) shown in the persistent sync status block.
SYNC_LABELS = {
    "pending": ("等待同步", "info"),
    "syncing": ("正在同步…", "info"),
    "synced": ("已同步到 GitHub", "success"),
    "conflict": ("远端已修改，等待处理", "warning"),
    "error": ("同步失败", "error"),
    "blocked": ("只读，未同步", "warning"),
    "local": ("仅保存到本地", "warning"),
    "unsynced": ("未同步", "warning"),
}

# state -> (mark, label) shown in the editor status bar after a save.
SYNC_STATUS_BAR = {
    "pending": ("…", "等待同步"),
    "syncing": ("…", "正在保存"),
    "synced": ("✓", "已保存到云端"),
    "conflict": ("!", "云端有冲突"),
    "error": ("✗", "保存失败"),
    "blocked": ("!", "只读未上传"),
    "local": ("•", "仅保存到本地"),
    "unsynced": ("•", "未同步"),
}
# winc/setStatus cuts longer text itself; keep the mark and state readable.
STATUS_BAR_TEXT_LIMIT = 48


def _status_clock(at: Any, pattern: str = "%H:%M") -> str:
    """Format a sync record timestamp as local time, or '' when unusable."""
    try:
        return time.strftime(pattern, time.localtime(float(at)))
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


_WEEKDAYS_ZH = ("一", "二", "三", "四", "五", "六", "日")


def _parse_gist_time(value: Any) -> datetime | None:
    """Parse a GitHub ISO-8601 timestamp into an aware datetime.

    Naive date-times are treated as UTC (how GitHub emits them); a bare
    calendar date without a time of day returns ``None``.
    """
    raw = str(value or "").strip()
    if not raw:
        return None
    iso = raw[:-1] + "+00:00" if raw[-1:] in ("Z", "z") else raw
    try:
        parsed = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        if "T" not in raw and " " not in raw:
            return None
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _format_gist_time(value: Any, *, tz: tzinfo | None = None) -> str:
    """Render a GitHub ISO-8601 timestamp as ``YYYY-MM-DD HH:MM:SS``.

    GitHub returns ``updated_at`` in UTC (for example
    ``2026-12-25T01:00:00Z``); the UI converts it to local wall-clock time
    (or to ``tz`` when given) so the displayed seconds match the user's
    clock.  Unparseable values fall back to the raw text cut to seconds.
    """
    raw = str(value or "").strip()
    if not raw:
        return ""
    parsed = _parse_gist_time(raw)
    if parsed is None:
        if "T" not in raw and " " not in raw:
            return raw
        return raw[:19].replace("T", " ")
    try:
        parsed = parsed.astimezone(tz) if tz is not None else parsed.astimezone()
    except (ValueError, OverflowError, OSError):
        return raw[:19].replace("T", " ")
    return parsed.strftime("%Y-%m-%d %H:%M:%S")


def _format_gist_relative_time(value: Any, *, now: datetime | None = None,
                               tz: tzinfo | None = None) -> str:
    """Compact GitHub-style timestamp for the Gist list.

    Today / yesterday / the last week show a relative label plus local
    ``HH:MM:SS`` (``今天 23:13:05``, ``昨天 23:58:00``,
    ``上周日 20:48:00``); older entries show just the local date
    (``2026-12-13``) like GitHub's Gist list.  ``now`` and ``tz`` exist for
    deterministic tests.
    """
    raw = str(value or "").strip()
    if not raw:
        return ""
    parsed = _parse_gist_time(raw)
    if parsed is None:
        return _format_gist_time(raw)
    try:
        if tz is not None:
            local_dt = parsed.astimezone(tz)
            base_now = now if now is not None else datetime.now(timezone.utc)
            if base_now.tzinfo is None:
                base_now = base_now.replace(tzinfo=tz)
            now_local = base_now.astimezone(tz)
        else:
            local_dt = parsed.astimezone()
            base_now = now if now is not None else datetime.now(timezone.utc)
            if base_now.tzinfo is None:
                base_now = base_now.astimezone()
            now_local = base_now.astimezone()
    except (ValueError, OverflowError, OSError):
        return _format_gist_time(raw, tz=tz)
    days = (now_local.date() - local_dt.date()).days
    clock = local_dt.strftime("%H:%M:%S")
    if days == 0:
        return f"今天 {clock}"
    if days == 1:
        return f"昨天 {clock}"
    if 2 <= days <= 6:
        return f"上周{_WEEKDAYS_ZH[local_dt.weekday()]} {clock}"
    return local_dt.strftime("%Y-%m-%d")


def _sync_status_bar_label(rec: dict) -> tuple[str, str]:
    state = str(rec.get("state") or "")
    mark, label = SYNC_STATUS_BAR.get(state, ("•", state or "同步"))
    if state == "synced" and str(rec.get("message") or "").startswith("已放弃本地修改"):
        # Discarding local edits restores the remote file; nothing was saved
        # to the cloud, so do not claim that in the status bar.
        return "•", "已恢复云端版本"
    return mark, label


def _sync_status_bar_text(rec: dict) -> str:
    """One-line status-bar text for a sync record (at most 48 characters)."""
    state = str(rec.get("state") or "")
    mark, label = _sync_status_bar_label(rec)
    name = " ".join(str(rec.get("name") or "").split())
    prefix = f"WinGists {mark} {label}"
    tail_parts: list[str] = []
    if name:
        tail_parts.append(name)
    if state not in ("pending", "syncing"):
        clock = _status_clock(rec.get("at"))
        if clock:
            tail_parts.append(clock)
    tail = " · ".join(tail_parts)
    if tail:
        room = STATUS_BAR_TEXT_LIMIT - len(prefix) - len(" · ")
        if len(tail) > room:
            tail = (tail[: max(0, room - 1)].rstrip() + "…") if room > 1 else ""
        if tail:
            return prefix + " · " + tail
    return prefix[:STATUS_BAR_TEXT_LIMIT]


def _sync_status_bar_tooltip(rec: dict) -> str:
    """Hover text with the full file name, time and sync message.

    Winc already prefixes the status item's tooltip with the plugin name
    (``WincGists: …``), so this text must not repeat it.  A plain successful
    upload also needs no extra message: the state label already says the file
    was saved to the cloud.
    """
    state = str(rec.get("state") or "")
    _mark, label = _sync_status_bar_label(rec)
    name = " ".join(str(rec.get("name") or "").split()) or "Gist 文件"
    clock = _status_clock(rec.get("at"), "%H:%M:%S")
    head = f"{name} · {label}"
    if clock:
        head += f"（{clock}）"
    message = str(rec.get("message") or "").strip()
    if state == "synced" and (message == "已同步到 GitHub。"
                              or message.startswith("已放弃本地修改")):
        message = ""
    return (head + (f"：{message}" if message else ""))[:400]


def _sync_page_status(rec: dict) -> tuple[str, str]:
    """Short status label (and tone) for the page's sync block.

    A successful sync has a few variants whose raw message repeats the
    generic "synced" label; name the actual outcome instead.
    """
    state = str(rec.get("state") or "")
    message = str(rec.get("message") or "").strip()
    if state == "synced":
        if message.startswith("已放弃本地修改"):
            return "已恢复云端版本", "info"
        if message.startswith("已用本地版本覆盖远端"):
            return "已覆盖远端", "success"
        if message.startswith("远端内容已与本地一致"):
            return "已与云端一致", "success"
    return SYNC_LABELS.get(state, (state or "未知状态", "warning"))


# --------------------------------------------------------------------------
# Node helpers
# --------------------------------------------------------------------------


def t(text: str, *, muted: bool = False, mono: bool = False,
      tone: str | None = None) -> dict:
    n: dict[str, Any] = {"type": "text", "text": str(text)}
    if muted:
        n["muted"] = True
    if mono:
        n["mono"] = True
    if tone:
        n["tone"] = tone
    return n


def h(text: str) -> dict:
    return {"type": "heading", "text": str(text)}


def sep() -> dict:
    return {"type": "separator"}


def btn(node_id: str, text: str, *, primary: bool = False,
        disabled: bool = False, tooltip: str | None = None,
        compact: bool = False) -> dict:
    n: dict[str, Any] = {"type": "button", "id": node_id, "text": text}
    if primary:
        n["primary"] = True
    if disabled:
        n["disabled"] = True
    if tooltip:
        n["tooltip"] = tooltip
    if compact:
        n["compact"] = True
    return n


def link(text: str, url: str) -> dict:
    return {"type": "link", "text": text, "url": url}


def row(children: list[dict], *, gap: int = 8) -> dict:
    return {"type": "box", "direction": "row", "gap": gap, "children": children}


def card(children: list[dict], *, click_id: str | None = None, grow: bool = False) -> dict:
    n: dict[str, Any] = {
        "type": "box",
        "style": "card",
        "direction": "column",
        "gap": 4,
        "children": children,
    }
    if click_id:
        n["id"] = click_id
        n["click"] = True
    if grow:
        n["grow"] = True
    return n


def list_item(children: list[dict], *, click_id: str) -> dict:
    """Compact clickable list row: no card chrome, only the theme's hover state."""
    return {
        "type": "box",
        "direction": "column",
        "gap": 0,
        "id": click_id,
        "click": True,
        "children": children,
    }


def code_block(text: str, language: str = "text") -> dict:
    return {"type": "code", "language": language, "text": text}


# --------------------------------------------------------------------------
# Small utilities
# --------------------------------------------------------------------------


def safe_cache_name(name: str) -> str:
    """A stable, Windows-safe file name for a Gist file name.

    Gist file names are usually simple but could contain ``/`` or other
    characters Windows rejects.  Backslashes/slashes become double
    underscores.  Over-long names are shortened with a hash of the original
    so opening the same Gist file always maps to the same cached path.
    """
    original = name or "untitled.txt"
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", original).strip(" .")
    if not cleaned:
        cleaned = "untitled.txt"
    if len(cleaned) > 110:
        digest = hashlib.sha1(original.encode("utf-8", "replace")).hexdigest()[:16]
        cleaned = cleaned[:90] + "-" + digest
    return cleaned


def _decode_gist_file(gist_file: dict) -> bytes:
    content = gist_file.get("content")
    if content is None:
        return b""
    if gist_file.get("encoding") == "base64":
        return base64.b64decode(content)
    return str(content).encode("utf-8")


def file_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _truncated_gist_file(gist_file: dict, data: bytes) -> bool:
    """True when ``data`` is not the complete file GitHub stores.

    The REST API returns at most 1 MB of a Gist file and sets
    ``truncated``.  A size mismatch is treated the same way, so a server
    that omits the flag cannot make us write an incomplete file back.
    """
    if gist_file.get("truncated"):
        return True
    size = gist_file.get("size")
    return isinstance(size, int) and size >= 0 and len(data) != size


def _safe_authorization_url(url: Any) -> bool:
    """Only allow a plain HTTPS URL to be handed to the OS/browser."""
    if not isinstance(url, str) or not url or any(ord(ch) < 0x21 for ch in url):
        return False
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False
    return (parsed.scheme == "https" and bool(parsed.netloc)
            and parsed.username is None and parsed.password is None)


def fetch_full_gist_file(gist_file: dict, *, timeout: float = REQUEST_TIMEOUT) -> bytes | None:
    """Fetch a Gist file that the API truncated, using its ``raw_url``.

    ``raw_url`` is unauthenticated by design (secret Gists are unlisted,
    not access-controlled), so no token leaves the API host.  Returns
    ``None`` when the URL is missing/unsafe or the result does not match
    the advertised size.
    """
    raw_url = gist_file.get("raw_url")
    if not _safe_authorization_url(raw_url):
        return None
    req = urllib.request.Request(
        raw_url,
        headers={"Accept": "text/plain", "User-Agent": f"WincGists/{PLUGIN_VERSION}"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read(MAX_FILE_BYTES + 1)
    except (urllib.error.URLError, http.client.HTTPException,
            TimeoutError, OSError, ValueError):
        return None
    if len(data) > MAX_FILE_BYTES:
        return None
    size = gist_file.get("size")
    if isinstance(size, int) and size >= 0 and len(data) != size:
        return None
    return data


def _first_line(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped[:80]
    return ""


def _plain_pick_text(value: Any, limit: int = 200) -> str:
    """Keep quick-pick text on one line and within Winc's small label limit."""
    text = " ".join(str(value or "").split())
    return text[:limit] or "(无描述)"


def _point_offset(text: str, point: Any) -> int | None:
    """Convert Winc's one-based {line, column} point to a Python string offset."""
    if not isinstance(point, dict):
        return None
    line = point.get("line")
    column = point.get("column")
    if not isinstance(line, int) or not isinstance(column, int):
        return None
    if line < 1 or column < 1:
        return None
    starts = [0]
    for index, char in enumerate(text):
        if char == "\n":
            starts.append(index + 1)
    if line > len(starts):
        return None
    return min(starts[line - 1] + column - 1, len(text))


def selected_text(editor: dict) -> str:
    """Return the primary/multi-selection text from a winc/getEditor result."""
    text = editor.get("text")
    if not isinstance(text, str):
        return ""
    selections = editor.get("selections")
    if not isinstance(selections, list):
        return ""
    parts: list[str] = []
    for selection in selections:
        if not isinstance(selection, dict):
            continue
        start = _point_offset(text, selection.get("start"))
        end = _point_offset(text, selection.get("end"))
        if start is None or end is None:
            continue
        if end > start:
            parts.append(text[start:end])
    return "\n".join(parts)


def normalize_path(path: str) -> str:
    """Comparison key for editor paths on Windows and POSIX alike."""
    value = path
    if os.name == "nt" and value.startswith("\\\\?\\"):
        # Winc or the OS may report an extended-length path while the cache
        # path was built without the prefix.
        value = value[4:]
    return os.path.normcase(os.path.abspath(value))


# --------------------------------------------------------------------------
# JSON-RPC transport
# --------------------------------------------------------------------------


class RpcError(Exception):
    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message

    def __str__(self) -> str:
        if self.code is None:
            return self.message
        return f"{self.message} (code {self.code})"


class WincRpc:
    """Content-Length framed JSON-RPC over stdin/stdout.

    Requests own the input stream while a reply is pending. Host
    notifications are deferred until the outer loop can dispatch them.
    """

    def __init__(self) -> None:
        self._next_id = 0
        self._queue_lock = threading.Lock()
        self._pending: deque[dict] = deque()
        # The OAuth poller runs on a worker thread and only emits
        # notifications; serialise complete frames so they can never
        # interleave with the main thread's replies.
        self._write_lock = threading.Lock()

    # ---- low level -----------------------------------------------------

    def read_message(self) -> dict | None:
        """Read one message from stdin; None at EOF."""
        stream = sys.stdin.buffer
        length: int | None = None
        # Headers end at the first empty line. Winc currently sends only
        # Content-Length, but tolerate extra headers (e.g. Content-Type).
        while True:
            line = stream.readline()
            if not line:
                return None
            if line in (b"\r\n", b"\n"):
                if length is None:
                    # A stray blank line before headers: skip.
                    continue
                break
            if line.lower().startswith(b"content-length:"):
                try:
                    length = int(line.split(b":", 1)[1].strip())
                except (IndexError, ValueError):
                    return None
        if length is None or length < 0:
            return None
        body = stream.read(length)
        if body is None or len(body) < length:
            return None
        try:
            msg = json.loads(body.decode("utf-8", "replace"))
        except json.JSONDecodeError as exc:
            print(f"wincgists: invalid JSON from Winc: {exc}", file=sys.stderr)
            return None
        return msg if isinstance(msg, dict) else None

    def send_message(self, msg: dict) -> None:
        body = json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        head = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        with self._write_lock:
            out = sys.stdout.buffer
            out.write(head)
            out.write(body)
            out.flush()

    def notify(self, method: str, params: dict) -> None:
        self.send_message({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method: str, params: dict) -> Any:
        """Call a Winc host request and await the reply for this id."""
        self._next_id += 1
        rid = self._next_id
        self.send_message({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        while True:
            # Notifications that arrive while waiting are parked for the
            # main loop so they are not handed back forever.
            msg = self.read_message()
            if msg is None:
                raise RpcError("Winc 关闭了 stdin")
            if "id" in msg and msg.get("id") == rid and "method" not in msg:
                if "error" in msg and msg["error"]:
                    err = msg["error"] or {}
                    raise RpcError(str(err.get("message", "unknown error")),
                                   err.get("code") if isinstance(err.get("code"), int) else None)
                return msg.get("result")
            if "id" in msg and "method" in msg:
                # We advertise no host-request handlers; reply so Winc
                # is not left waiting.
                self.send_message({
                    "jsonrpc": "2.0", "id": msg.get("id"),
                    "error": {"code": -32601, "message": "Method not found"},
                })
                continue
            self._pending.append(msg)

    def pop_pending(self) -> dict | None:
        with self._queue_lock:
            return self._pending.popleft() if self._pending else None


# --------------------------------------------------------------------------
# GitHub API errors
# --------------------------------------------------------------------------


class GistError(Exception):
    pass


class GistApiError(GistError):
    """A GitHub REST failure that also carries the HTTP status (if any)."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def github_request_json(base: str, token: str, path: str,
                        method: str = "GET", payload: Any = None,
                        timeout: float = REQUEST_TIMEOUT) -> Any:
    """One GitHub REST call with no RPC, token-store or UI side effects.

    Safe to call from the background sync worker: everything it needs is
    passed in explicitly.  Raises GistApiError on failure.
    """
    url = base.rstrip("/") + path
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": f"WincGists/{PLUGIN_VERSION}",
        "Authorization": "Bearer " + token,
    }
    if data is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            body = exc.read().decode("utf-8", "replace")
            try:
                js = json.loads(body)
                detail = str(js.get("message") or js.get("error") or "")[:300]
            except Exception:
                detail = body[:300]
        except Exception:
            pass
        finally:
            exc.close()
        if exc.code == 401:
            prefix = "GitHub 登录无效或已过期（401），请重新登录"
        elif exc.code == 403:
            prefix = "GitHub 拒绝访问（403）：权限不足或触发了 API 速率限制"
        elif exc.code == 404:
            prefix = "GitHub 上找不到该资源（404）"
        elif exc.code == 422:
            prefix = "GitHub 拒绝了请求（422）"
        else:
            prefix = f"GitHub API 错误（{exc.code}）"
        if detail:
            prefix += f"：{detail}"
        raise GistApiError(prefix, status=exc.code) from None
    except urllib.error.URLError as exc:
        raise GistApiError(f"无法连接 GitHub API：{exc.reason}") from None
    except TimeoutError:
        raise GistApiError(f"连接 GitHub API 超时（{int(timeout)}s）") from None
    except (OSError, http.client.HTTPException) as exc:
        raise GistApiError(f"无法连接 GitHub API：{exc}") from None
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return None


# --------------------------------------------------------------------------
# GitHub OAuth Device Flow and encrypted token storage
# --------------------------------------------------------------------------


DEVICE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"


class OAuthError(Exception):
    def __init__(self, code: str, description: str = "", *,
                 transient: bool = False, interval: float | None = None):
        super().__init__(description or code)
        self.code = code
        self.description = description
        self.transient = transient
        self.interval = interval

    def __str__(self) -> str:
        if self.description:
            return f"{self.code}: {self.description}"
        return self.code


class TokenStoreError(Exception):
    pass


def default_data_root() -> Path:
    """Directory writable by a Winc code plugin.

    Winc starts code-plugin processes at Low integrity on Windows.  A Low
    process cannot create files below the normal (Medium) LocalAppData
    directory, so credentials and cache live in the user's LocalLow folder,
    which is specifically intended for low-integrity processes.
    """
    override = os.environ.get("WINC_GISTS_CONFIG_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        profile = os.environ.get("USERPROFILE") or str(Path.home())
        return Path(profile) / "AppData" / "LocalLow" / "WincGists"
    config = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(config) / "winc-gists"


def default_token_path() -> Path:
    return default_data_root() / "oauth.json"


def default_cache_root() -> Path:
    override = os.environ.get("WINC_GISTS_CONFIG_DIR", "").strip()
    if override:
        return Path(override).expanduser() / "cache"
    if os.name == "nt":
        return default_data_root() / "cache"
    cache_home = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(cache_home) / "winc-gists" / "cache"


CACHE_ROOT = default_cache_root()


class TokenStore:
    """Persist OAuth credentials without ever writing the plaintext on Windows.

    Windows uses CryptProtectData (DPAPI, current-user scope).  Other
    platforms fall back to an owner-only file (mode 0600); their desktop
    keyrings are not available through the Python standard library.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_token_path()

    @staticmethod
    def _dpapi(protect: bool, data: bytes) -> bytes:
        if not data:
            raise TokenStoreError("DPAPI 不接受空数据")
        try:
            import ctypes
            from ctypes import wintypes

            class DATA_BLOB(ctypes.Structure):
                _fields_ = [
                    ("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
                ]

            crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            buf = ctypes.create_string_buffer(data, len(data))
            blob_in = DATA_BLOB(len(data),
                                ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
            blob_out = DATA_BLOB()
            flags = 0x01  # CRYPTPROTECT_UI_FORBIDDEN: never show a prompt
            if protect:
                fn = crypt32.CryptProtectData
                fn.argtypes = [ctypes.POINTER(DATA_BLOB), wintypes.LPCWSTR,
                               ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                               wintypes.DWORD, ctypes.POINTER(DATA_BLOB)]
                fn.restype = wintypes.BOOL
                ok = fn(ctypes.byref(blob_in), "WincGists OAuth credentials",
                        None, None, None, flags, ctypes.byref(blob_out))
            else:
                fn = crypt32.CryptUnprotectData
                fn.argtypes = [ctypes.POINTER(DATA_BLOB), ctypes.c_void_p,
                               ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                               wintypes.DWORD, ctypes.POINTER(DATA_BLOB)]
                fn.restype = wintypes.BOOL
                ok = fn(ctypes.byref(blob_in), None, None, None, None,
                        flags, ctypes.byref(blob_out))
            if not ok:
                raise TokenStoreError(
                    f"Windows DPAPI {'加密' if protect else '解密'}失败"
                    f"（错误 {ctypes.get_last_error()}）")
            kernel32.LocalFree.argtypes = [ctypes.c_void_p]
            kernel32.LocalFree.restype = ctypes.c_void_p
            try:
                return ctypes.string_at(blob_out.pbData, blob_out.cbData)
            finally:
                kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))
        except TokenStoreError:
            raise
        except Exception as exc:
            raise TokenStoreError(f"Windows DPAPI 调用失败：{exc}") from None

    def load(self) -> dict | None:
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise TokenStoreError(f"无法读取登录凭据：{exc}") from None
        try:
            envelope = json.loads(text)
            if not isinstance(envelope, dict) or envelope.get("version") != 1:
                raise ValueError("unsupported envelope")
            protection = envelope.get("protection")
            blob = base64.b64decode(str(envelope.get("payload") or ""), validate=True)
            if protection == "dpapi":
                if os.name != "nt":
                    raise TokenStoreError("该登录凭据由 Windows DPAPI 保护，当前系统无法解密")
                raw = self._dpapi(False, blob)
            elif protection == "plain":
                if os.name == "nt":
                    raise TokenStoreError("Windows 上不接受未受 DPAPI 保护的登录凭据")
                raw = blob
            else:
                raise ValueError("unsupported protection")
            record = json.loads(raw.decode("utf-8"))
            if not isinstance(record, dict):
                raise ValueError("token record is not an object")
            if not isinstance(record.get("access_token"), str) or not record["access_token"]:
                raise ValueError("missing access token")
            return record
        except TokenStoreError:
            raise
        except Exception as exc:
            raise TokenStoreError(f"登录凭据文件损坏或无法解密：{exc}") from None

    def save(self, tokens: dict) -> None:
        if not isinstance(tokens, dict) or not tokens.get("access_token"):
            raise TokenStoreError("没有可保存的 OAuth access token")
        raw = json.dumps(tokens, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if os.name == "nt":
            protection = "dpapi"
            blob = self._dpapi(True, raw)
        else:
            protection = "plain"
            blob = raw
        envelope = {
            "version": 1,
            "protection": protection,
            "payload": base64.b64encode(blob).decode("ascii"),
        }
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                os.chmod(self.path.parent, 0o700)
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(envelope, fh, ensure_ascii=False, separators=(",", ":"))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
            if os.name != "nt":
                os.chmod(self.path, 0o600)
        except OSError as exc:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise TokenStoreError(f"无法保存登录凭据：{exc}") from None

    def clear(self) -> None:
        errors: list[str] = []
        for path in (self.path, self.path.with_name(self.path.name + ".tmp")):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                errors.append(str(exc))
        if errors:
            raise TokenStoreError("无法删除登录凭据：" + "; ".join(errors))


def _oauth_token_record(payload: dict, *, now: int | None = None,
                        previous: dict | None = None,
                        api_base: str | None = None) -> dict:
    """Turn a GitHub token response into the small record we persist."""
    if not isinstance(payload, dict) or not isinstance(payload.get("access_token"), str) \
            or not payload["access_token"]:
        raise OAuthError("invalid_response", "GitHub 未返回 access_token")
    stamp = int(time.time() if now is None else now)
    record: dict[str, Any] = {
        "access_token": payload["access_token"],
        "obtained_at": stamp,
    }
    for key in ("token_type", "scope", "refresh_token"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            record[key] = value
    if previous:
        if "refresh_token" not in record and isinstance(previous.get("refresh_token"), str):
            record["refresh_token"] = previous["refresh_token"]
        for key in ("login", "client_id", "token_type", "scope"):
            if key not in record and previous.get(key):
                record[key] = previous[key]
    for source, target in (("expires_in", "expires_at"),
                           ("refresh_token_expires_in", "refresh_expires_at")):
        try:
            seconds = int(payload.get(source))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            seconds = 0
        if seconds > 0:
            record[target] = stamp + seconds
    if previous and "refresh_token_expires_in" not in payload \
            and "refresh_token" not in payload and previous.get("refresh_expires_at") is not None:
        record["refresh_expires_at"] = previous["refresh_expires_at"]
    # poll_access_token()/refresh() already return a normalised record; keep
    # its absolute expiry stamps when the application normalises it again.
    for key in ("expires_at", "refresh_expires_at"):
        if key not in record and isinstance(payload.get(key), (int, float)):
            record[key] = int(payload[key])
    # Bind the credential to the server it was issued by.  Without this a
    # user who changes ``apiBase`` would send api.github.com's token to the
    # new host (and a malicious/compromised setting could exfiltrate it).
    if isinstance(api_base, str) and api_base:
        record["api_base"] = api_base
    elif previous and isinstance(previous.get("api_base"), str):
        record["api_base"] = previous["api_base"]
    return record


class GitHubOAuth:
    """Minimal GitHub OAuth Device Flow client (public client, no secret)."""

    def __init__(self, client_id: str, oauth_base: str, api_base: str = DEFAULT_API_BASE,
                 timeout: float = REQUEST_TIMEOUT) -> None:
        self.client_id = client_id
        self.oauth_base = oauth_base.rstrip("/")
        self.api_base = api_base.rstrip("/")
        self.timeout = timeout
        self._user_agent = f"WincGists/{PLUGIN_VERSION}"

    @staticmethod
    def _parse_body(raw: bytes) -> dict:
        text = raw.decode("utf-8", "replace")
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
        # GitHub normally honours Accept: application/json; tolerate a
        # form-encoded response from an older endpoint as well.
        try:
            values = urllib.parse.parse_qs(text, keep_blank_values=True)
            return {k: v[-1] for k, v in values.items()}
        except Exception:
            return {}

    @staticmethod
    def _interval(value: Any) -> float | None:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if number > 0 else None

    def _post_form(self, path: str, fields: dict[str, str]) -> dict:
        data = urllib.parse.urlencode(fields).encode("utf-8")
        req = urllib.request.Request(
            self.oauth_base + path,
            data=data,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": self._user_agent,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read()
            except Exception:
                raw = b""
            finally:
                exc.close()
            parsed = self._parse_body(raw)
            code = str(parsed.get("error") or f"http_{exc.code}")
            description = str(parsed.get("error_description") or "")[:300]
            raise OAuthError(code, description, transient=exc.code >= 500 or exc.code == 429,
                             interval=self._interval(parsed.get("interval"))) from None
        except urllib.error.URLError as exc:
            raise OAuthError("network", f"无法连接 GitHub：{exc.reason}", transient=True) from None
        except TimeoutError:
            raise OAuthError("network", f"连接 GitHub 超时（{int(self.timeout)}s）",
                             transient=True) from None
        except OSError as exc:
            raise OAuthError("network", f"无法连接 GitHub：{exc}", transient=True) from None
        parsed = self._parse_body(raw)
        if not parsed:
            raise OAuthError("invalid_response", "GitHub 返回了无法解析的响应")
        return parsed

    def request_device_code(self, scope: str = OAUTH_SCOPE) -> dict:
        payload = self._post_form("/login/device/code",
                                  {"client_id": self.client_id, "scope": scope})
        if payload.get("error"):
            raise OAuthError(str(payload["error"]),
                             str(payload.get("error_description") or "")[:300],
                             interval=self._interval(payload.get("interval")))
        device_code = payload.get("device_code")
        user_code = payload.get("user_code")
        uri = payload.get("verification_uri") or payload.get("verification_uri_complete")
        if not all(isinstance(v, str) and v for v in (device_code, user_code, uri)):
            raise OAuthError("invalid_response", "GitHub 返回的设备授权信息不完整")
        if not _safe_authorization_url(uri):
            raise OAuthError("invalid_response", "GitHub 返回的授权地址不是有效的 HTTPS 地址")
        try:
            expires_in = max(1, int(payload.get("expires_in", 900)))
        except (TypeError, ValueError):
            expires_in = 900
        interval = self._interval(payload.get("interval")) or 5.0
        return {
            "device_code": device_code,
            "user_code": user_code,
            "verification_uri": uri,
            "expires_in": expires_in,
            "interval": interval,
        }

    def _token_request(self, fields: dict[str, str], *, previous: dict | None = None) -> dict:
        payload = self._post_form("/login/oauth/access_token", fields)
        if payload.get("error"):
            raise OAuthError(str(payload["error"]),
                             str(payload.get("error_description") or "")[:300],
                             interval=self._interval(payload.get("interval")))
        return payload

    def poll_access_token(self, device_code: str) -> dict:
        payload = self._token_request({
            "client_id": self.client_id,
            "device_code": device_code,
            "grant_type": DEVICE_GRANT_TYPE,
        })
        return _oauth_token_record(payload, api_base=self.api_base)

    def refresh(self, refresh_token: str, previous: dict | None = None) -> dict:
        payload = self._token_request({
            "client_id": self.client_id,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        })
        return _oauth_token_record(payload, previous=previous, api_base=self.api_base)

    def fetch_login(self, access_token: str) -> str:
        req = urllib.request.Request(
            self.api_base + "/user",
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": self._user_agent,
                "Authorization": "Bearer " + access_token,
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            login = data.get("login") if isinstance(data, dict) else None
            return login if isinstance(login, str) else ""
        except Exception:
            return ""


def oauth_error_message(code: str, description: str = "") -> str:
    messages = {
        "expired_token": "GitHub 授权码已过期，请重新点击「通过 GitHub 登录」。",
        "access_denied": "你拒绝了 GitHub 授权。需要时请重新登录。",
        "device_flow_disabled": "该 GitHub OAuth App 尚未启用 Device Flow，请先在应用设置中勾选 Enable Device Flow。",
        "incorrect_client_credentials": "GitHub OAuth Client ID 无效，请检查 OAuth App 配置。",
        "unsupported_grant_type": "GitHub OAuth 配置不支持设备流。",
        "bad_refresh_token": "GitHub 登录已过期，请重新登录。",
        "invalid_grant": "GitHub 登录已失效，请重新登录。",
        "network": "无法连接 GitHub，请检查网络后重试。",
        "invalid_response": "GitHub 返回了意外的响应，请稍后重试。",
    }
    base = messages.get(code, f"GitHub OAuth 失败（{code}）。")
    if description and code not in ("network", "invalid_response"):
        return f"{base} {description[:200]}".strip()
    return base


# --------------------------------------------------------------------------
# The application
# --------------------------------------------------------------------------

_WINRT_OPEN_URI_PS = r"""
$ErrorActionPreference = 'Stop'
try {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    $launcher = [Windows.System.Launcher, Windows.System, ContentType = WindowsRuntime]
    $extensions = [System.WindowsRuntimeSystemExtensions]
    $asTask = $null
    foreach ($method in $extensions.GetMethods()) {
        if ($method.Name -eq 'AsTask' -and $method.GetParameters().Count -eq 1 -and
            $method.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1') {
            $asTask = $method
            break
        }
    }
    if (-not $asTask) { exit 3 }
    $invoke = $asTask.MakeGenericMethod([bool])
    $operation = $launcher::LaunchUriAsync([Uri]$env:WINC_GISTS_OPEN_URL)
    $task = $invoke.Invoke($null, @($operation))
    if (-not $task.Wait(8000)) { exit 4 }
    if ($task.Result) { exit 0 } else { exit 5 }
} catch {
    exit 6
}
"""


def open_authorization_page(url: str) -> bool:
    """Open an OAuth page in the user's normal browser from a Low-IL plugin.

    Winc starts code plugins at Low integrity.  Its ``winc/openUrl`` helper
    ultimately launches ``rundll32 url.dll,FileProtocolHandler`` at that same
    Low integrity; when the default browser (Edge) is already running as a
    normal Medium-integrity process, Edge only shows the "existing instance is
    running with elevated privileges" prompt instead of navigating.

    On Windows, ask the brokered WinRT ``Windows.System.Launcher`` to open the
    URI.  Unlike ``ShellExecute`` or ``explorer.exe URL`` from a Low-IL
    process, the WinRT broker activates the already-running default browser at
    its normal integrity and adds a tab without the Edge restart prompt.
    Windows PowerShell 5.1 is present on supported Windows versions and
    exposes the WinRT projection.  On non-Windows systems return False and let
    the caller fall back to Winc's own ``winc/openUrl``.
    """
    if os.name != "nt" or not _safe_authorization_url(url):
        return False
    script = _WINRT_OPEN_URI_PS
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    powershell = os.path.join(system_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    env = dict(os.environ)
    env["WINC_GISTS_OPEN_URL"] = url
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        completed = subprocess.run(
            [
                powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-EncodedCommand", encoded,
            ],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=12, close_fds=True, creationflags=creationflags, env=env,
        )
        return completed.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def copy_text_to_clipboard(text: str) -> bool:
    """Put plain Unicode text on the Windows clipboard from the plugin process.

    Winc's page protocol has no clipboard request, so use the Win32 clipboard
    API directly.  The plugin runs at Low integrity; the clipboard is a
    per-window-station resource and is writable from there.  Retry briefly if
    another application currently has the clipboard open.  Non-Windows hosts
    return False so the caller can ask the user to copy manually.
    """
    if os.name != "nt" or not isinstance(text, str) or not text:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.OpenClipboard.argtypes = [wintypes.HWND]
        user32.OpenClipboard.restype = wintypes.BOOL
        user32.EmptyClipboard.restype = wintypes.BOOL
        user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
        user32.SetClipboardData.restype = ctypes.c_void_p
        user32.CloseClipboard.restype = wintypes.BOOL
        kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        kernel32.GlobalAlloc.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalUnlock.restype = wintypes.BOOL
        kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
        kernel32.GlobalFree.restype = ctypes.c_void_p

        data = (text + "\0").encode("utf-16-le")
        opened = False
        for _ in range(10):
            if user32.OpenClipboard(None):
                opened = True
                break
            time.sleep(0.02)
        if not opened:
            return False
        handle = None
        try:
            if not user32.EmptyClipboard():
                return False
            # GMEM_MOVEABLE: ownership of the block passes to the clipboard
            # after SetClipboardData succeeds.
            handle = kernel32.GlobalAlloc(0x0002, len(data))
            if not handle:
                return False
            pointer = kernel32.GlobalLock(handle)
            if not pointer:
                return False
            ctypes.memmove(pointer, data, len(data))
            kernel32.GlobalUnlock(handle)
            if not user32.SetClipboardData(13, handle):  # CF_UNICODETEXT
                return False
            handle = None
            return True
        finally:
            if handle:
                kernel32.GlobalFree(handle)
            user32.CloseClipboard()
    except Exception:
        return False


class WincGistsApp:
    def __init__(self) -> None:
        self.rpc = WincRpc()
        self.settings: dict = {}
        self.tabs: set = set()

        self._token: Any = UNSET
        self._token_kind: str | None = None
        self._auth_lock = threading.RLock()
        self.token_store = TokenStore()
        self._oauth_client: GitHubOAuth | None = None
        self._oauth_record: dict | None = None
        self._oauth_loaded = False
        self._oauth_flow: dict | None = None
        self.auth_error: str | None = None
        self.gists: list[dict] = []
        self.loaded = False
        self.loading = False
        self.auto_attempted = False

        self.view = "list"                 # "list" | "detail"
        self.query = ""
        self.current: dict | None = None
        self.current_id: str | None = None
        self.error: str | None = None
        self.notice: str | None = None
        self.notice_tone = "success"

        # normalized local cache path -> (gist id, gist file name)
        self.opened: dict[str, tuple[str, str]] = {}
        # normalized local cache path -> reason saving is unsafe
        self.readonly: dict[str, str] = {}
        self.last_opened: tuple[str, str] | None = None
        # sha256 of the file content the user actually edited in Winc, keyed
        # by normalized editor path. Used to detect a remote change between
        # opening the file and saving it back.
        self.opened_bases: dict[str, str] = {}
        self.show_more = False
        # Detail JSON prefetched off the RPC thread so opening a file from
        # the tree does not wait for a GitHub round trip.  Only the list
        # revision and its matching details live here; a list refresh or
        # account/settings change invalidates the whole cache.
        self._detail_cond = threading.Condition()
        self._detail_cache: dict[str, dict] = {}
        self._detail_inflight: set[str] = set()
        self._detail_queue: deque[str] = deque()
        self._detail_generation = 0
        self._detail_token = ""
        self._detail_base = ""
        self._detail_workers: list[threading.Thread] = []
        self._main_thread_id = threading.get_ident()
        # ---- background save/sync engine ---------------------------------
        # Every write back to GitHub (Ctrl+S auto-sync, manual retry and
        # conflict resolution) runs on one worker thread.  Network I/O never
        # happens on the RPC thread, and only one request per file can be in
        # flight, so an older upload can never overwrite a newer local save.
        self._sync_cond = threading.Condition()
        self._sync_records: dict[str, dict] = {}
        self._sync_seq: dict[str, int] = {}
        self._sync_creds: dict[str, tuple[str, str, str]] = {}
        self._sync_force: dict[str, bool] = {}
        self._sync_queue: deque[str] = deque()
        self._sync_queued: set[str] = set()
        self._sync_running: str | None = None
        self._sync_worker: threading.Thread | None = None
        self._sync_epoch = 0
        self._sync_ids: dict[str, int] = {}
        self._sync_keys: dict[int, str] = {}
        self._sync_next_id = 0

    # ---- settings / token ----------------------------------------------

    def _load_oauth_record(self) -> dict | None:
        with self._auth_lock:
            if self._oauth_loaded:
                return self._oauth_record
            self._oauth_loaded = True
            try:
                record = self.token_store.load()
            except TokenStoreError as exc:
                self._oauth_record = None
                self.auth_error = str(exc)
                return None
            if isinstance(record, dict) and isinstance(record.get("access_token"), str) \
                    and record["access_token"]:
                self._oauth_record = record
            else:
                self._oauth_record = None
            return self._oauth_record

    def _discard_oauth_record_locked(self, *, clear_store: bool = True) -> None:
        if clear_store:
            try:
                self.token_store.clear()
            except TokenStoreError as exc:
                self.auth_error = str(exc)
        self._oauth_record = None
        self._oauth_loaded = True

    def get_oauth_client(self) -> GitHubOAuth:
        if self._oauth_client is not None:
            return self._oauth_client
        client_id = os.environ.get("WINC_GISTS_CLIENT_ID", "").strip() or GITHUB_CLIENT_ID
        override = os.environ.get("WINC_GISTS_OAUTH_BASE", "").strip()
        api = self.api_base()
        if override:
            oauth_base = override
        else:
            parsed = urllib.parse.urlparse(api)
            if (parsed.hostname or "").lower() == "api.github.com":
                oauth_base = "https://github.com"
            else:
                # GitHub Enterprise Server serves the OAuth endpoints at the
                # appliance root, not under /api/v3.
                oauth_base = f"{parsed.scheme}://{parsed.netloc}"
        self._oauth_client = GitHubOAuth(client_id, oauth_base, api)
        return self._oauth_client

    def _refresh_oauth_locked(self, record: dict) -> dict | None:
        refresh_token = record.get("refresh_token")
        if not isinstance(refresh_token, str) or not refresh_token:
            self.auth_error = "GitHub 登录已过期，请重新点击「通过 GitHub 登录」。"
            self._discard_oauth_record_locked()
            return None
        refresh_expires = record.get("refresh_expires_at")
        if isinstance(refresh_expires, (int, float)) and time.time() >= refresh_expires:
            self.auth_error = "GitHub 登录已过期，请重新点击「通过 GitHub 登录」。"
            self._discard_oauth_record_locked()
            return None
        try:
            client = self.get_oauth_client()
            updated = client.refresh(refresh_token, previous=record)
        except GistError as exc:
            self.auth_error = str(exc)
            return None
        except OAuthError as exc:
            self.auth_error = oauth_error_message(exc.code, exc.description)
            if not exc.transient and exc.code in (
                    "bad_refresh_token", "invalid_grant", "access_denied", "expired_token"):
                self._discard_oauth_record_locked()
            return None
        except Exception as exc:
            self.auth_error = f"刷新 GitHub 登录失败：{exc}"
            return None
        if not isinstance(updated, dict) or not isinstance(updated.get("access_token"), str):
            self.auth_error = "GitHub 刷新登录时返回了意外的响应。"
            return None
        updated["client_id"] = getattr(client, "client_id", "")
        # Keep the refreshed credential bound to the same API origin.  The
        # binding is what stops `apiBase` changes from leaking the token.
        updated.setdefault("api_base", record.get("api_base") or self.api_base())
        save_error: str | None = None
        try:
            self.token_store.save(updated)
        except TokenStoreError as exc:
            # The refreshed token is still usable in memory; make the
            # persistence problem visible instead of silently dropping it.
            save_error = str(exc)
        self._oauth_record = updated
        self._oauth_loaded = True
        self.auth_error = save_error
        return updated

    def get_token(self, *, reset: bool = False, force_refresh: bool = False) -> str | None:
        """Prefer the OAuth credential, then fall back to a configured PAT."""
        with self._auth_lock:
            if reset:
                self._token = UNSET
                self._token_kind = None
            if not force_refresh and self._token is not UNSET:
                return self._token  # type: ignore[return-value]
            if threading.get_ident() != self._main_thread_id:
                # Worker threads must never read stdin (winc/getSecret) or
                # refresh credentials; the RPC thread owns both.  Callers
                # snapshot a token on the RPC thread before handing work off.
                return None

            token: str | None = None
            kind: str | None = None
            record = self._oauth_record if self._oauth_loaded else self._load_oauth_record()
            current_base = self.api_base()
            if record:
                bound = record.get("api_base")
                if not isinstance(bound, str) or not bound:
                    self.auth_error = ("已保存的 GitHub 登录缺少服务器绑定信息；"
                                       "为避免把令牌发给其他地址，请重新登录。")
                    record = None
                elif (self._normalize_api_base(bound)
                      != self._normalize_api_base(current_base)):
                    self.auth_error = (
                        f"已保存的 GitHub 登录属于 {bound}，当前 API 地址是 {current_base}；"
                        "为避免把令牌发给其他服务器，请重新登录。"
                    )
                    record = None
            if record:
                access = record.get("access_token")
                expires_at = record.get("expires_at")
                expiring = isinstance(expires_at, (int, float)) \
                    and time.time() >= expires_at - OAUTH_REFRESH_SKEW
                if isinstance(access, str) and access and not expiring and not force_refresh:
                    token, kind = access, "oauth"
                else:
                    updated = self._refresh_oauth_locked(record)
                    if updated and isinstance(updated.get("access_token"), str):
                        token, kind = updated["access_token"], "oauth"

            if not token:
                try:
                    res = self.rpc.request("winc/getSecret", {"key": TOKEN_KEY})
                    if isinstance(res, dict):
                        value = res.get("value")
                        if isinstance(value, str) and value.strip():
                            token = value.strip()
                            kind = "pat"
                except RpcError:
                    token, kind = None, None
            if not token:
                # Useful for local testing; Winc's real paths are the
                # encrypted OAuth store and winc/getSecret above.
                env = (os.environ.get("WINC_GISTS_TOKEN", "").strip()
                       or os.environ.get("GISTPAD_TOKEN", "").strip())
                if env:
                    token, kind = env, "pat"
            if token and kind == "pat" and not self._bind_pat_host(token):
                token, kind = None, None
            self._token = token
            self._token_kind = kind
            return token

    @staticmethod
    def _normalize_api_base(value: str) -> str:
        return str(value or "").strip().rstrip("/").lower()

    def _api_host(self) -> str:
        return (urllib.parse.urlparse(self.api_base()).hostname or "").lower()

    def _pat_binding_path(self) -> Path:
        return self.token_store.path.with_name("pat-binding.json")

    def _bind_pat_host(self, token: str) -> bool:
        """Remember which server a PAT was first used with.

        A PAT has no server identity of its own, so a changed ``apiBase``
        could otherwise send it to an attacker-controlled host.  Replacing
        the token itself re-binds it (the fingerprint changes).
        """
        host = self._api_host()
        fingerprint = hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()[:32]
        path = self._pat_binding_path()
        binding: Any = None
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(record, dict):
                binding = record.get("binding")
        except (OSError, ValueError):
            binding = None
        if isinstance(binding, dict) and binding.get("fingerprint") == fingerprint:
            bound_host = binding.get("host")
            if isinstance(bound_host, str) and bound_host \
                    and bound_host.lower() != host:
                self.auth_error = (
                    f"已配置的 Personal Access Token 只允许用于 {bound_host}，"
                    f"当前 API 地址是 {host}。请改回该服务器，或重新配置 token。"
                )
                return False
            return True
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(
                {"binding": {"fingerprint": fingerprint, "host": host}},
                ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            # A read-only data directory must not make the token unusable.
            pass
        return True

    def api_base(self) -> str:
        raw = (os.environ.get("WINC_GISTS_API_BASE")
               or os.environ.get("GISTPAD_API_BASE")
               or self.settings.get(API_BASE_KEY) or DEFAULT_API_BASE)
        base = str(raw).strip().rstrip("/")
        if not (base.startswith("https://") or base.startswith("http://")):
            raise GistError("设置 apiBase 必须是以 https:// 或 http:// 开头的 URL")
        return base

    # ---- GitHub REST ----------------------------------------------------

    def api(self, path: str, method: str = "GET", payload: Any = None) -> Any:
        token = self.get_token()
        if not token:
            raise GistError(
                "尚未登录 GitHub。请在 WincGists 页面点「通过 GitHub 登录」，"
                "或在 Winc 设置 → 插件 → WincGists 中配置 Personal Access Token（githubToken）。"
            )
        url = self.api_base() + path
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        for attempt in range(2):
            headers = {
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": f"WincGists/{PLUGIN_VERSION}",
                "Authorization": "Bearer " + token,
            }
            if data is not None:
                headers["Content-Type"] = "application/json; charset=utf-8"
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                    raw = resp.read()
                    if not raw:
                        return None
                    try:
                        return json.loads(raw.decode("utf-8", "replace"))
                    except json.JSONDecodeError:
                        return None
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    body = exc.read().decode("utf-8", "replace")
                    try:
                        js = json.loads(body)
                        detail = str(js.get("message") or js.get("error") or "")[:300]
                    except Exception:
                        detail = body[:300]
                except Exception:
                    pass
                finally:
                    exc.close()
                if exc.code == 401 and attempt == 0 and self._token_kind == "oauth":
                    refreshed = self.get_token(force_refresh=True)
                    if refreshed and refreshed != token:
                        token = refreshed
                        continue
                if exc.code == 401:
                    prefix = "GitHub 登录无效或已过期（401），请重新登录"
                elif exc.code == 403:
                    prefix = "GitHub 拒绝访问（403）：权限不足或触发了 API 速率限制"
                elif exc.code == 404:
                    prefix = "GitHub 上找不到该资源（404）"
                elif exc.code == 422:
                    prefix = "GitHub 拒绝了请求（422）"
                else:
                    prefix = f"GitHub API 错误（{exc.code}）"
                if detail:
                    prefix += f"：{detail}"
                raise GistError(prefix) from None
            except urllib.error.URLError as exc:
                raise GistError(f"无法连接 GitHub API：{exc.reason}") from None
            except TimeoutError:
                raise GistError(f"连接 GitHub API 超时（{int(REQUEST_TIMEOUT)}s）") from None
            except OSError as exc:
                raise GistError(f"无法连接 GitHub API：{exc}") from None
        raise GistError("GitHub API 请求失败")

    # ---- background detail prefetch -------------------------------------

    def _fetch_gist_detail_bg(self, gid: str, token: str, base: str) -> dict | None:
        """Fetch one Gist detail for the prefetch worker.

        This runs on a worker thread and deliberately never touches stdin or
        the token store: the caller passes a snapshot of the credentials and
        API base captured on the RPC thread.  Any failure simply leaves the
        cache empty; the click path will then do the normal synchronous
        request and report errors as before.
        """
        url = base.rstrip("/") + "/gists/" + urllib.parse.quote(gid, safe="")
        req = urllib.request.Request(url, headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": f"WincGists/{PLUGIN_VERSION}",
            "Authorization": "Bearer " + token,
        }, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                raw = resp.read()
            data = json.loads(raw.decode("utf-8", "replace"))
        except (urllib.error.URLError, http.client.HTTPException,
                TimeoutError, OSError, ValueError):
            return None
        if isinstance(data, dict) and data.get("id") == gid:
            return data
        return None

    def _detail_worker(self) -> None:
        while True:
            with self._detail_cond:
                while not self._detail_queue:
                    self._detail_cond.wait()
                gid = self._detail_queue.popleft()
                if gid in self._detail_cache or gid in self._detail_inflight:
                    continue
                self._detail_inflight.add(gid)
                generation = self._detail_generation
                token = self._detail_token
                base = self._detail_base
            data = self._fetch_gist_detail_bg(gid, token, base)
            with self._detail_cond:
                if generation != self._detail_generation:
                    # A refresh/login changed the list while this request was
                    # in flight; its result belongs to an obsolete revision.
                    continue
                self._detail_inflight.discard(gid)
                if data is not None and gid not in self._detail_cache:
                    # A sync (PATCH) may have stored a fresher payload while
                    # this prefetch was in flight; never overwrite it with the
                    # older GET response.
                    self._detail_cache[gid] = data

    def _ensure_detail_workers_locked(self) -> None:
        while len(self._detail_workers) < DETAIL_PREFETCH_WORKERS:
            worker = threading.Thread(
                target=self._detail_worker,
                name=f"wincgists-detail-{len(self._detail_workers) + 1}",
                daemon=True,
            )
            self._detail_workers.append(worker)
            worker.start()

    def _queue_detail_prefetch(self, gids: list[str], token: str, base: str) -> None:
        with self._detail_cond:
            self._detail_generation += 1
            self._detail_cache.clear()
            self._detail_inflight.clear()
            self._detail_queue.clear()
            seen: set[str] = set()
            for gid in gids:
                if isinstance(gid, str) and gid and gid not in seen:
                    seen.add(gid)
                    self._detail_queue.append(gid)
            self._detail_token = token
            self._detail_base = base.rstrip("/")
            if self._detail_queue:
                self._ensure_detail_workers_locked()
                self._detail_cond.notify_all()

    def _clear_detail_prefetch(self) -> None:
        with self._detail_cond:
            self._detail_generation += 1
            self._detail_cache.clear()
            self._detail_inflight.clear()
            self._detail_queue.clear()
            self._detail_token = ""
            self._detail_base = ""

    def _prioritize_detail(self, gid: str) -> None:
        if not isinstance(gid, str) or not gid:
            return
        with self._detail_cond:
            if not self._detail_token:
                return
            if gid in self._detail_cache or gid in self._detail_inflight:
                return
            try:
                self._detail_queue.remove(gid)
            except ValueError:
                pass
            self._detail_queue.appendleft(gid)
            self._ensure_detail_workers_locked()
            self._detail_cond.notify_all()

    def _remember_detail(self, data: Any) -> None:
        if not isinstance(data, dict):
            return
        gid = data.get("id")
        if not isinstance(gid, str) or not gid:
            return
        with self._detail_cond:
            self._detail_cache[gid] = data

    def _remember_synced_gist(self, gid: str, gist: dict) -> None:
        """Apply the fresh Gist payload returned by a successful upload.

        GitHub bumps ``updated_at`` in the PATCH response.  Push it into the
        in-memory list summary and the open detail so the displayed time
        refreshes as soon as the sync worker re-renders, without waiting for
        a full list reload.
        """
        self._remember_detail(gist)
        if self.current_id == gid:
            self.current = gist
        updated = gist.get("updated_at")
        if not isinstance(updated, str) or not updated:
            return
        for item in self.gists:
            if isinstance(item, dict) and str(item.get("id") or "") == gid:
                item["updated_at"] = updated
                break

    def _cached_detail(self, gid: str) -> dict | None:
        with self._detail_cond:
            data = self._detail_cache.get(gid)
        return data if isinstance(data, dict) else None

    def _forget_detail(self, gid: str) -> None:
        with self._detail_cond:
            self._detail_cache.pop(gid, None)

    def _start_detail_prefetch(self) -> None:
        # Unit tests swap in a FakeRpc; only the real transport talks to Winc
        # and should spawn network workers after a list refresh.
        if not isinstance(self.rpc, WincRpc):
            return
        token = self.get_token()
        if not token:
            return
        try:
            base = self.api_base()
        except GistError:
            return
        gids = [str(g["id"]) for g in self.gists
                if isinstance(g, dict) and isinstance(g.get("id"), str)]
        self._queue_detail_prefetch(gids, token, base)

    # ---- data loading ---------------------------------------------------

    def reload_gists(self) -> None:
        if self.loading:
            return
        self.loading = True
        self.error = None
        self.render()
        try:
            data = self.api("/gists?per_page=100&page=1")
            if not isinstance(data, list):
                raise GistError("GitHub API 返回了意外的数据结构")
            self.gists = [g for g in data if isinstance(g, dict) and g.get("id")]
            self.loaded = True
            self._start_detail_prefetch()
        except GistError as exc:
            self.error = str(exc)
        except Exception as exc:  # defensive: never crash the main loop
            self.error = f"加载 Gist 失败：{exc}"
        finally:
            self.loading = False
            self.render()
            self.update_status()

    def open_gist(self, gid: str, *, force: bool = False) -> None:
        summary = next((g for g in self.gists if g.get("id") == gid), None)
        self.view = "detail"
        self.current_id = gid
        self.current = summary if isinstance(summary, dict) else {"id": gid}
        self.error = None
        self.show_more = False
        cached = None if force else self._cached_detail(gid)
        if cached is not None:
            self.current = cached
            self.loading = False
            self.render()
            return
        self.loading = True
        self.render()
        try:
            data = self.api("/gists/" + urllib.parse.quote(gid, safe=""))
            if isinstance(data, dict):
                self.current = data
                self._remember_detail(data)
            else:
                raise GistError("GitHub API 返回了意外的数据结构")
        except GistError as exc:
            self.error = str(exc)
        except Exception as exc:
            self.error = f"加载 Gist 详情失败：{exc}"
        finally:
            self.loading = False
            self.render()

    # ---- interactions ---------------------------------------------------

    def ask_input(self, title: str, value: str = "", placeholder: str = "") -> str | None:
        try:
            res = self.rpc.request("winc/showInput", {
                "title": title[:100],
                "value": value,
                "placeholder": placeholder,
            })
        except RpcError as exc:
            self.error = f"无法打开输入框：{exc}"
            self.render()
            return None
        if isinstance(res, dict):
            v = res.get("value")
            return v if isinstance(v, str) else None
        return None

    def ask_pick(self, title: str, items: list[dict], selected: int = 0) -> int | None:
        try:
            res = self.rpc.request("winc/showPick", {
                "title": title[:100],
                "items": items,
                "selected": selected,
            })
        except RpcError as exc:
            self.error = f"无法打开选择框：{exc}"
            self.render()
            return None
        if isinstance(res, dict):
            idx = res.get("index")
            if isinstance(idx, int) and 0 <= idx < len(items):
                return idx
        return None

    def get_editor(self, *, include_text: bool = True) -> dict | None:
        try:
            res = self.rpc.request("winc/getEditor", {"text": include_text})
        except RpcError:
            return None
        return res if isinstance(res, dict) else None

    def editor_has_unsaved_changes(self, path: Path) -> bool:
        """Whether Winc holds unsaved edits for this exact cache file.

        winc/getEditor only reports the active (or most recently used) text
        document, so it misses dirty background tabs.  winc/readFile with
        unsaved reads the live buffer of any open text tab instead, which
        lets us compare the actual editor bytes with the cache on disk.
        """
        key = normalize_path(str(path))
        try:
            res = self.rpc.request(
                "winc/readFile", {"path": str(path), "unsaved": True}
            )
        except RpcError:
            # The buffer cannot be read.  Fall back to the active document's
            # modified flag, and otherwise keep a previously opened path
            # conservative rather than risk replacing its unsaved bytes.
            ed = self.get_editor(include_text=False)
            if isinstance(ed, dict) and ed.get("modified") is True:
                ed_path = ed.get("path")
                if isinstance(ed_path, str) and normalize_path(ed_path) == key:
                    return True
            return key in self.opened
        if not isinstance(res, dict):
            return key in self.opened
        text = res.get("text")
        if not isinstance(text, str):
            # A binary or otherwise non-text tab cannot be edited as text.
            return False
        try:
            disk = path.read_bytes()
        except OSError:
            return False
        return text.encode("utf-8") != disk

    # ---- GitHub OAuth Device Flow ---------------------------------------

    def action_oauth_login(self) -> None:
        self.notice = None
        self.error = None
        with self._auth_lock:
            if self._oauth_flow is not None:
                self.render()
                return
            self.auth_error = None
        try:
            client = self.get_oauth_client()
            device = client.request_device_code(OAUTH_SCOPE)
        except GistError as exc:
            self.auth_error = str(exc)
            self.render()
            return
        except OAuthError as exc:
            self.auth_error = oauth_error_message(exc.code, exc.description)
            self.render()
            return
        except Exception as exc:
            self.auth_error = f"无法开始 GitHub 登录：{exc}"
            self.render()
            return

        try:
            expires_in = max(1, int(device.get("expires_in", 900)))
            interval = max(0.01, float(device.get("interval", 5.0)))
        except (TypeError, ValueError):
            expires_in, interval = 900, 5.0
        flow: dict[str, Any] = {
            "device_code": device["device_code"],
            "user_code": device["user_code"],
            "verification_uri": device["verification_uri"],
            "interval": interval,
            "expires_in": expires_in,
            "started_at": time.time(),
            "deadline": time.time() + expires_in,
            "cancel": threading.Event(),
            "thread": None,
        }
        with self._auth_lock:
            if self._oauth_flow is not None:
                self.render()
                return
            self._oauth_flow = flow

        # Render the one-time code first, then open the browser.  On Windows
        # use the WinRT Launcher broker rather than Winc's Low-integrity
        # rundll32 helper (which makes Edge show an elevated-instance prompt).
        # Fall back to winc/openUrl where the broker path is unavailable.
        self.render()
        self.update_status()
        opened = open_authorization_page(flow["verification_uri"])
        if not opened:
            try:
                self.rpc.notify("winc/openUrl", {"url": flow["verification_uri"]})
            except Exception:
                pass
        thread = threading.Thread(
            target=self._oauth_poll_worker,
            args=(flow, client),
            name="wincgists-oauth",
            daemon=True,
        )
        flow["thread"] = thread
        thread.start()

    def action_oauth_cancel(self) -> None:
        with self._auth_lock:
            flow = self._oauth_flow
            if flow is not None:
                flow["cancel"].set()
                self._oauth_flow = None
        self.notice = "已取消 GitHub 登录。"
        self.render()
        self.update_status()

    def action_copy_oauth_code(self) -> None:
        """Copy the active Device Flow user code for quick pasting in GitHub."""
        with self._auth_lock:
            flow = self._oauth_flow
            code = str(flow.get("user_code") or "") if flow else ""
        if not code:
            self.notice = "当前没有可复制的授权码。"
            self.notice_tone = "error"
        elif copy_text_to_clipboard(code):
            self.notice = "授权码已复制，可直接到 GitHub 页面粘贴。"
            self.notice_tone = "success"
        else:
            self.notice = "无法写入系统剪贴板，请手动选择授权码复制。"
            self.notice_tone = "error"
        self.render()
        self.update_status()

    def action_copy_raw_url(self, index: int) -> None:
        """Copy the GitHub RAW URL of the indexed file in the current Gist."""
        items = self._file_items()
        if index < 0 or index >= len(items):
            self.notice = "该文件已不存在，请刷新 Gist 详情。"
            self.notice_tone = "error"
            self.render()
            return
        name, gist_file = items[index]
        raw_url = gist_file.get("raw_url")
        if not isinstance(raw_url, str) or not raw_url.strip():
            self.notice = f"GitHub 没有返回 {name} 的 RAW 链接，请刷新详情后重试。"
            self.notice_tone = "error"
            self.render()
            return
        if copy_text_to_clipboard(raw_url.strip()):
            self.notice = f"已复制 {name} 的 RAW 链接。"
            self.notice_tone = "success"
        else:
            self.notice = "无法写入系统剪贴板，请稍后重试。"
            self.notice_tone = "error"
        self.render()

    def action_pick_raw_url(self, gid: str) -> None:
        """Pick a file from the list tree and copy its RAW URL.

        The Gist list response already carries each file's ``raw_url``.  Only
        when it does not do we fall back to fetching (or reusing the prefetched)
        Gist detail, so copying a RAW link normally needs no extra request and
        never enters the detail page.
        """
        self.notice = None
        self.notice_tone = "success"
        if not isinstance(gid, str) or not gid:
            return
        summary = next(
            (g for g in self.gists if isinstance(g, dict) and g.get("id") == gid),
            None,
        )
        if not isinstance(summary, dict):
            self.notice = "该 Gist 已不在当前列表中，请刷新后重试。"
            self.notice_tone = "error"
            self.render()
            return

        gist = self._cached_detail(gid) or summary
        items = self._file_items_for(gist)
        if not items:
            self.notice = "这个 Gist 没有文件，无法复制 RAW 链接。"
            self.notice_tone = "error"
            self.render()
            return

        choices: list[dict] = []
        for name, gist_file in items:
            raw_url = gist_file.get("raw_url")
            detail = ""
            size = gist_file.get("size")
            if isinstance(size, int):
                detail = f"{size} B"
            if not isinstance(raw_url, str) or not raw_url.strip():
                detail = (detail + " · " if detail else "") + "无 RAW 链接"
            choices.append({"label": name, "detail": detail})

        desc = " ".join(str(summary.get("description") or gist.get("description") or "").split())
        title = f"复制 RAW 链接 · {desc}" if desc else "复制 RAW 链接"
        pick = self.ask_pick(title, choices, 0)
        if pick is None:
            return
        name, gist_file = items[pick]
        raw_url = gist_file.get("raw_url")

        if not isinstance(raw_url, str) or not raw_url.strip():
            # The list summary normally includes raw_url.  If it does not,
            # resolve it from detail data without leaving the list view.
            detail_data = self._cached_detail(gid)
            if detail_data is None:
                try:
                    data = self.api("/gists/" + urllib.parse.quote(gid, safe=""))
                except GistError as exc:
                    self.notice = f"无法获取 {name} 的 RAW 链接：{exc}"
                    self.notice_tone = "error"
                    self.render()
                    return
                if isinstance(data, dict):
                    self._remember_detail(data)
                    detail_data = data
            if isinstance(detail_data, dict):
                for detail_name, detail_file in self._file_items_for(detail_data):
                    if detail_name == name:
                        raw_url = detail_file.get("raw_url")
                        break

        if not isinstance(raw_url, str) or not raw_url.strip():
            self.notice = f"GitHub 没有返回 {name} 的 RAW 链接，请刷新列表后重试。"
            self.notice_tone = "error"
            self.render()
            return
        if copy_text_to_clipboard(raw_url.strip()):
            self.notice = f"已复制 {name} 的 RAW 链接。"
            self.notice_tone = "success"
        else:
            self.notice = "无法写入系统剪贴板，请稍后重试。"
            self.notice_tone = "error"
        self.render()

    def action_oauth_logout(self) -> None:
        with self._auth_lock:
            flow = self._oauth_flow
            if flow is not None:
                flow["cancel"].set()
                self._oauth_flow = None
            clear_error: str | None = None
            try:
                self.token_store.clear()
            except TokenStoreError as exc:
                clear_error = str(exc)
            self._oauth_record = None
            self._oauth_loaded = True
            self._token = UNSET
            self._token_kind = None
            self.auth_error = clear_error
            self.error = None
            self.loaded = False
            self.gists = []
            self.current = None
            self.current_id = None
            self.view = "list"
            self.auto_attempted = False
            self._reset_sync(clear_records=True)
        self._clear_detail_prefetch()
        self.notice = "已退出 WincGists 的 GitHub 登录。"
        self.render()
        self.update_status()

    def _oauth_finish_error(self, flow: dict, code: str, description: str = "") -> None:
        with self._auth_lock:
            if self._oauth_flow is not flow:
                return
            self._oauth_flow = None
            self.auth_error = oauth_error_message(code, description)
        self.render()

    def _oauth_finish_success(self, flow: dict, payload: dict,
                              client: GitHubOAuth) -> None:
        try:
            record = _oauth_token_record(payload, api_base=client.api_base)
            record["client_id"] = str(getattr(client, "client_id", "") or "")
            login = ""
            try:
                login = client.fetch_login(record["access_token"])
            except Exception:
                login = ""
            if isinstance(login, str) and login.strip():
                record["login"] = login.strip()[:100]
                login = record["login"]
            with self._auth_lock:
                if self._oauth_flow is not flow or flow["cancel"].is_set():
                    return
            storage_error: str | None = None
            try:
                self.token_store.save(record)
            except TokenStoreError as exc:
                # The authorization itself succeeded. Keep using the token in
                # memory for this session, but make the persistence failure
                # visible so it is not mistaken for a rejected authorization.
                storage_error = str(exc)
            with self._auth_lock:
                if self._oauth_flow is not flow or flow["cancel"].is_set():
                    return
                self._oauth_record = record
                self._oauth_loaded = True
                self._token = record["access_token"]
                self._token_kind = "oauth"
                self._oauth_flow = None
                self.auth_error = storage_error
                self.loaded = False
                self.gists = []
                self.current = None
                self.current_id = None
                self.view = "list"
                self.auto_attempted = True
                self._reset_sync(clear_records=True)
                self.notice = (
                    "GitHub 授权成功，但登录凭据未能保存；本次会话仍可使用，退出 Winc 后需要重新登录。"
                    if storage_error else "GitHub 授权成功。"
                )
        except Exception as exc:
            self._oauth_finish_error(flow, "invalid_response", str(exc)[:200])
            return
        self._clear_detail_prefetch()
        # The worker only sends winc/render notifications and REST calls;
        # it never reads stdin, so it can safely kick off the first load.
        self.reload_gists()

    def _oauth_poll_worker(self, flow: dict, client: GitHubOAuth) -> None:
        interval = float(flow["interval"])
        deadline = float(flow["deadline"])
        transient_failures = 0
        try:
            while True:
                remaining = deadline - time.time()
                if remaining <= 0:
                    self._oauth_finish_error(flow, "expired_token")
                    return
                if flow["cancel"].wait(min(interval, remaining)):
                    return
                if time.time() >= deadline:
                    self._oauth_finish_error(flow, "expired_token")
                    return
                try:
                    payload = client.poll_access_token(flow["device_code"])
                except OAuthError as exc:
                    if exc.code == "authorization_pending":
                        transient_failures = 0
                        continue
                    if exc.code == "slow_down":
                        transient_failures = 0
                        interval = exc.interval if exc.interval else interval + 5.0
                        interval = max(0.01, interval)
                        flow["interval"] = interval
                        continue
                    if exc.transient:
                        transient_failures += 1
                        if transient_failures <= OAUTH_NETWORK_RETRIES:
                            interval = min(interval + 1.0, 30.0)
                            continue
                    self._oauth_finish_error(flow, exc.code, exc.description)
                    return
                except Exception as exc:
                    self._oauth_finish_error(flow, "invalid_response", str(exc)[:200])
                    return
                if flow["cancel"].is_set():
                    return
                self._oauth_finish_success(flow, payload, client)
                return
        except Exception as exc:
            self._oauth_finish_error(flow, "invalid_response", str(exc)[:200])

    # ---- cache paths -----------------------------------------------------

    def cache_path(self, gid: str, name: str) -> Path:
        return self._cache_folder(gid) / safe_cache_name(name)

    def _cache_folder(self, gid: str) -> Path:
        return CACHE_ROOT / safe_cache_name(gid)

    def _cache_meta_path(self, gid: str) -> Path:
        return self._cache_folder(gid) / CACHE_META_NAME

    def load_cache_meta(self, gid: str) -> dict:
        """Per-Gist cache bookkeeping: last-synced hashes and timestamp."""
        try:
            data = json.loads(self._cache_meta_path(gid).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        files = data.get("files") if isinstance(data, dict) else None
        updated = data.get("gist_updated_at") if isinstance(data, dict) else None
        return {
            "files": files if isinstance(files, dict) else {},
            "gist_updated_at": updated if isinstance(updated, str) else None,
        }

    def save_cache_meta(self, gid: str, meta: dict) -> None:
        folder = self._cache_folder(gid)
        try:
            folder.mkdir(parents=True, exist_ok=True)
            tmp = folder / (CACHE_META_NAME + ".tmp")
            tmp.write_text(json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
                           encoding="utf-8")
            os.replace(tmp, folder / CACHE_META_NAME)
        except OSError:
            pass

    def record_cache_base(self, gid: str, name: str, data: bytes, *,
                          truncated: bool = False) -> None:
        meta = self.load_cache_meta(gid)
        meta["files"][name] = {
            "sha256": file_sha256(data),
            "size": len(data),
            "truncated": bool(truncated),
        }
        if self.current_id == gid and isinstance((self.current or {}).get("updated_at"), str):
            meta["gist_updated_at"] = self.current["updated_at"]
        self.save_cache_meta(gid, meta)

    def _cache_entry(self, gid: str, name: str) -> dict:
        entry = self.load_cache_meta(gid)["files"].get(name)
        return entry if isinstance(entry, dict) else {}

    def _cache_base(self, gid: str, name: str) -> str | None:
        sha = self._cache_entry(gid, name).get("sha256")
        return sha if isinstance(sha, str) and sha else None

    def write_cache_bytes(self, gid: str, name: str, data: bytes) -> Path:
        folder = self._cache_folder(gid)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / safe_cache_name(name)
        path.write_bytes(data)
        return path

    def write_cache_file(self, gid: str, name: str, gist_file: dict) -> Path:
        return self.write_cache_bytes(gid, name, _decode_gist_file(gist_file))

    def _file_items(self) -> list[tuple[str, dict]]:
        return self._file_items_for(self.current or {})

    def _file_items_for(self, gist: dict) -> list[tuple[str, dict]]:
        files = gist.get("files") or {}
        if not isinstance(files, dict):
            return []
        return sorted(((str(k), v) for k, v in files.items() if isinstance(v, dict)),
                      key=lambda kv: kv[0].lower())

    # ---- actions ---------------------------------------------------------

    def action_open_file(self, index: int) -> None:
        items = self._file_items()
        if index < 0 or index >= len(items) or not self.current:
            return
        name, gist_file = items[index]
        gid = str(self.current.get("id") or self.current_id or "")
        if not gid:
            return
        self.notice = None
        self.notice_tone = "success"
        self.error = None
        local_modified = False
        remote_updated = False
        incomplete = False
        try:
            path = self.cache_path(gid, name)
            key = normalize_path(str(path))
            self.readonly.pop(key, None)
            incoming = _decode_gist_file(gist_file)
            incomplete = _truncated_gist_file(gist_file, incoming)
            if incomplete:
                # The REST API truncates files above 1 MB.  Pull the real
                # bytes from raw_url so saving can never write back a
                # truncated file; if that also fails, open read-only.
                full = fetch_full_gist_file(gist_file)
                if full is not None:
                    incoming, incomplete = full, False
            remote_hash = file_sha256(incoming)
            local = path.read_bytes() if path.exists() else None
            local_hash = file_sha256(local) if local is not None else None
            base = self._cache_base(gid, name)
            write = True
            opened_base: str | None = remote_hash
            dirty_editor = False
            if local is not None and local_hash != remote_hash:
                if base and local_hash == base:
                    if self.editor_has_unsaved_changes(path):
                        # The cache on disk still matches the old base, but
                        # Winc is holding newer, unsaved bytes in memory.
                        # Refreshing the cache here would advance
                        # opened_bases while the editor kept the old buffer,
                        # making the next save look conflict-free.
                        dirty_editor = True
                        local_modified = True
                        write = False
                        opened_base = base
                    else:
                        # The local file is exactly what we last synced, so
                        # only GitHub moved.  Refresh the cache instead of
                        # opening a stale copy that would later overwrite the
                        # new content.
                        remote_updated = True
                elif base and remote_hash == base:
                    # Only the local file changed; keep the user's edits.
                    local_modified = True
                    write = False
                    opened_base = base
                else:
                    pick = self.ask_pick(
                        f"{name}：本地缓存和 GitHub 上的内容都变了",
                        [
                            {"label": "取消打开"},
                            {"label": "打开本地版本", "detail": "保存前还会再次检查远端"},
                            {"label": "用远端内容覆盖本地缓存", "detail": "本地未保存的修改会丢失"},
                        ],
                        0,
                    )
                    if pick is None or pick == 0:
                        return
                    write = pick == 2
                    local_modified = not write
                    # Opening the local version means the editor content is
                    # still based on the old remote revision.  Keep that
                    # baseline so saving must ask before replacing the newer
                    # remote version.
                    opened_base = remote_hash if write else base
            if write:
                path = self.write_cache_bytes(gid, name, incoming)
                self.record_cache_base(gid, name, incoming, truncated=incomplete)
                # The cache now equals the remote revision: any previous
                # pending/conflict state for this file is obsolete.
                self._forget_sync_record(key)
            if incomplete:
                self.readonly[key] = "GitHub 未返回完整文件内容"
        except Exception as exc:
            self.error = f"无法准备缓存文件：{exc}"
            self.render()
            return
        self.opened[normalize_path(str(path))] = (gid, name)
        # Track the remote revision the editor content is based on.  A local
        # or dirty buffer keeps the old base so saving still reports the
        # remote change; a fresh (or clean, successfully refreshed) open
        # advances to the remote hash.
        if opened_base:
            self.opened_bases[normalize_path(str(path))] = opened_base
        else:
            self.opened_bases.pop(normalize_path(str(path)), None)
        self.last_opened = (gid, name)

        if incomplete:
            self.notice_tone = "warning"
            self.notice = (f"{name} 超过 GitHub API 的 1 MB 返回上限，无法取得完整内容；"
                           "已打开的内容仅供查看，保存已禁用。请在 GitHub 网页上编辑。")
        elif dirty_editor:
            self.notice_tone = "warning"
            self.notice = (f"检测到 {name} 在 Winc 编辑器中有未保存的修改，"
                           "GitHub 上的新版本尚未写入本地缓存；保存时会再次确认，"
                           "不会自动覆盖远端。请先保存或关闭编辑器后再刷新。")
        elif local_modified:
            self.notice_tone = "warning"
            self.notice = (f"检测到本地缓存 {name} 有未写回 Gist 的修改，已保留本地内容并打开。"
                           "在编辑器里按 Ctrl+S 保存会自动同步回 GitHub，"
                           "也可回到此页点「立即同步」。")
        elif remote_updated:
            self.notice_tone = "info"
            self.notice = "GitHub 上的内容已更新，已把最新版本同步到本地缓存并打开。"

        # winc/openFile is a notification (no JSON-RPC id); Winc answers
        # unknown requests with -32601. Only an optional line/column jump
        # returns a result.  A clean open needs no banner: the editor opens
        # it, and the status block below reports any later save/sync work.
        self.rpc.notify("winc/openFile", {"path": str(path), "view": "text"})
        self.render()

    def action_open_tree_file(self, gid: str, index: int) -> None:
        """Open a file straight from the tree without leaving the list page."""
        summary = next((g for g in self.gists if g.get("id") == gid), None)
        self.current_id = gid
        self.current = summary if isinstance(summary, dict) else {"id": gid}
        self.error = None
        data = self._cached_detail(gid)
        if data is None:
            try:
                data = self.api("/gists/" + urllib.parse.quote(gid, safe=""))
            except Exception as exc:
                self.current = None
                self.error = f"无法加载 Gist：{exc}"
                self.render()
                return
            self._remember_detail(data)
        if not isinstance(data, dict):
            self.current = None
            self.error = "GitHub API 返回了意外的数据结构"
            self.render()
            return
        self.current = data
        self.action_open_file(index)

    # ---- background save/sync engine ------------------------------------

    def auto_sync_enabled(self) -> bool:
        value = self.settings.get(AUTO_SYNC_KEY, True)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() not in ("false", "0", "off", "no")
        if value is None:
            return True
        return bool(value)

    def _sync_sid_locked(self, key: str) -> int:
        sid = self._sync_ids.get(key)
        if sid is None:
            self._sync_next_id += 1
            sid = self._sync_next_id
            self._sync_ids[key] = sid
            self._sync_keys[sid] = key
        return sid

    def _sync_record_locked(self, key: str, gid: str, name: str) -> dict:
        rec = self._sync_records.get(key)
        if rec is None or rec.get("gid") != gid or rec.get("name") != name:
            rec = {
                "sid": self._sync_sid_locked(key),
                "key": key,
                "gid": gid,
                "name": name,
                "state": "unsynced",
                "message": "",
                "at": time.time(),
                "conflict": None,
                "error_kind": None,
            }
            self._sync_records[key] = rec
        return rec

    def _sync_set_locked(self, key: str, gid: str, name: str, state: str,
                         message: str, *, error_kind: str | None = None,
                         conflict: dict | None = None) -> dict:
        rec = self._sync_record_locked(key, gid, name)
        rec["state"] = state
        rec["message"] = message
        rec["at"] = time.time()
        rec["error_kind"] = error_kind
        rec["conflict"] = conflict
        return rec

    def sync_status(self, key: str) -> dict | None:
        """Snapshot of the sync record for one cache file, or None."""
        with self._sync_cond:
            rec = self._sync_records.get(key)
            if rec is None:
                return None
            copy = dict(rec)
            conflict = rec.get("conflict")
            copy["conflict"] = dict(conflict) if isinstance(conflict, dict) else None
            return copy

    def _latest_sync_record(self) -> dict | None:
        """The save/sync event the status bar should currently show.

        Work in flight wins over finished records so the bar reports
        "正在保存" while an upload runs; otherwise the most recently
        updated record (success, conflict or failure) is shown.
        """
        with self._sync_cond:
            records = list(self._sync_records.values())
        if not records:
            return None
        for state in ("syncing", "pending"):
            active = [r for r in records if r.get("state") == state]
            if active:
                records = active
                break
        rec = max(records, key=lambda r: float(r.get("at") or 0))
        return dict(rec)

    def _reset_sync(self, *, clear_records: bool) -> None:
        """Forget queued work; results from the old epoch are dropped."""
        with self._sync_cond:
            self._sync_epoch += 1
            self._sync_queue.clear()
            self._sync_queued.clear()
            self._sync_force.clear()
            self._sync_creds.clear()
            self._sync_seq.clear()
            if clear_records:
                self._sync_records.clear()
                self._sync_ids.clear()
                self._sync_keys.clear()
            self._sync_cond.notify_all()

    def _forget_sync_record(self, key: str) -> None:
        """Drop the status/queue for a file that was just refreshed from remote."""
        with self._sync_cond:
            self._sync_seq[key] = self._sync_seq.get(key, 0) + 1
            self._sync_records.pop(key, None)
            self._sync_force.pop(key, None)
            self._sync_queued.discard(key)
            try:
                self._sync_queue.remove(key)
            except ValueError:
                pass
            self._sync_cond.notify_all()

    def _ensure_sync_worker_locked(self) -> None:
        worker = self._sync_worker
        if worker is not None and worker.is_alive():
            return
        worker = threading.Thread(target=self._sync_worker_loop,
                                  name="wincgists-sync", daemon=True)
        self._sync_worker = worker
        worker.start()

    def _enqueue_sync(self, key: str, gid: str, name: str, *,
                      force: bool = False, refresh_token: bool = False) -> bool:
        """Queue one file to be written back to GitHub (RPC thread only)."""
        self.error = None
        try:
            base = self.api_base()
        except GistError as exc:
            with self._sync_cond:
                self._sync_set_locked(key, gid, name, "error", str(exc),
                                      error_kind="config")
            self.update_status()
            return False
        token = (self.get_token(force_refresh=True) if refresh_token
                 else self.get_token())
        kind = self._token_kind or "pat"
        if not token:
            msg = self.auth_error or (
                "尚未登录 GitHub。请在 WincGists 页面点「通过 GitHub 登录」，"
                "或在 Winc 设置 → 插件 → WincGists 中配置 Personal Access Token（githubToken）。"
            )
            with self._sync_cond:
                self._sync_set_locked(key, gid, name, "error", msg,
                                      error_kind="auth")
            self.update_status()
            return False
        with self._sync_cond:
            self._sync_record_locked(key, gid, name)
            self._sync_seq[key] = self._sync_seq.get(key, 0) + 1
            if force:
                self._sync_force[key] = True
            self._sync_creds[key] = (token, kind, base)
            already = (self._sync_running == key) or (key in self._sync_queued)
            if not already:
                self._sync_set_locked(
                    key, gid, name, "pending",
                    "已保存到本地缓存，等待同步到 GitHub…")
                self._sync_queue.append(key)
                self._sync_queued.add(key)
                self._ensure_sync_worker_locked()
            self._sync_cond.notify_all()
        self.update_status()
        return True

    def _sync_worker_loop(self) -> None:
        while True:
            with self._sync_cond:
                while not self._sync_queue:
                    self._sync_cond.wait()
                key = self._sync_queue.popleft()
                self._sync_queued.discard(key)
                if self._sync_running is not None:
                    # Defensive: this is the only consumer thread.
                    continue
                rec = self._sync_records.get(key)
                creds = self._sync_creds.get(key)
                if rec is None or creds is None:
                    continue
                gid, name = rec["gid"], rec["name"]
                seq = self._sync_seq.get(key, 0)
                force = self._sync_force.pop(key, False)
                epoch = self._sync_epoch
                self._sync_running = key
                rec["state"] = "syncing"
                rec["message"] = "正在检查远端版本并同步到 GitHub…"
                rec["at"] = time.time()
                rec["conflict"] = None
                rec["error_kind"] = None
            self.render()
            self.update_status()
            result = self._perform_sync(key, gid, name, creds, force, epoch)
            with self._sync_cond:
                self._sync_running = None
                if epoch == self._sync_epoch and key in self._sync_records:
                    if self._sync_seq.get(key, 0) > seq:
                        # A newer local save arrived while this pass was in
                        # flight.  If this pass already wrote the older
                        # snapshot to GitHub, the remote now equals it: advance
                        # the baseline so the re-run does not mistake our own
                        # upload for a concurrent remote edit.
                        if result.get("kind") == "ok":
                            gist = result.get("gist")
                            if isinstance(gist, dict):
                                self._remember_synced_gist(gid, gist)
                            uploaded_sha = result.get("uploaded_sha")
                            if isinstance(uploaded_sha, str) and uploaded_sha:
                                self.opened_bases[key] = uploaded_sha
                            synced_bytes = result.get("synced_bytes")
                            if isinstance(synced_bytes, (bytes, bytearray)):
                                self.record_cache_base(gid, name, bytes(synced_bytes))
                        # The newest bytes are already on disk; run again so
                        # the newest content wins.
                        self._sync_set_locked(
                            key, gid, name, "pending",
                            "本地又有新的保存，等待同步最新版本…")
                        if key not in self._sync_queued:
                            self._sync_queue.appendleft(key)
                            self._sync_queued.add(key)
                    else:
                        self._apply_sync_result_locked(key, gid, name, result)
                self._sync_cond.notify_all()
            self.render()
            self.update_status()

    @staticmethod
    def _sync_error_result(exc: GistError) -> dict:
        status = getattr(exc, "status", None)
        if status == 401:
            kind = "auth"
            message = f"{exc}。本地修改仍保留；请重新登录后点「重试同步」。"
        elif isinstance(status, int):
            kind = "api"
            message = f"{exc}。本地修改仍保留，可点「重试同步」。"
        else:
            kind = "network"
            message = f"{exc}。本地修改仍保留，可点「重试同步」。"
        return {"kind": "error", "error_kind": kind, "message": message}

    def _perform_sync(self, key: str, gid: str, name: str,
                      creds: tuple[str, str, str], force: bool,
                      epoch: int) -> dict:
        """Network + disk part of one sync pass; no shared-state mutation."""
        token, _kind, base = creds
        if key in self.readonly:
            return {"kind": "blocked",
                    "message": f"只读：{self.readonly[key]}。本地修改不会写回 GitHub。"}
        path = self.cache_path(gid, name)
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            return {"kind": "error", "error_kind": "missing",
                    "message": "本地缓存文件不存在（可能已被移动或删除），无法同步。"}
        except OSError as exc:
            return {"kind": "error", "error_kind": "local",
                    "message": f"无法读取本地缓存文件：{exc}"}
        local_hash = file_sha256(data)
        gist_path = "/gists/" + urllib.parse.quote(gid, safe="")
        try:
            remote = github_request_json(base, token, gist_path, "GET")
        except GistError as exc:
            return self._sync_error_result(exc)
        if not isinstance(remote, dict):
            return {"kind": "error", "error_kind": "response",
                    "message": "GitHub API 返回了意外的数据结构，已取消同步。"}
        remote_files = remote.get("files")
        remote_file = remote_files.get(name) if isinstance(remote_files, dict) else None
        if not isinstance(remote_file, dict):
            return {"kind": "error", "error_kind": "notfound",
                    "message": (f"GitHub 上的这个 Gist 已经没有文件 {name}"
                                "（可能已在别处被删除或重命名）。本地修改仍保留，未写入任何内容。")}
        remote_data = _decode_gist_file(remote_file)
        if _truncated_gist_file(remote_file, remote_data):
            # The API truncates large files at 1 MB.  Compare against the
            # real bytes, never the truncated preview.
            full = fetch_full_gist_file(remote_file)
            if full is None:
                return {"kind": "error", "error_kind": "truncated",
                        "message": ("GitHub 未返回该文件的完整远端版本（被截断），"
                                    "且无法通过 raw_url 取得完整内容；无法安全确认远端是否变化，"
                                    "已取消同步。本地修改仍保留。")}
            remote_data = full
        remote_hash = file_sha256(remote_data)
        if local_hash == remote_hash:
            return {"kind": "ok", "message": "远端内容已与本地一致。",
                    "uploaded_sha": local_hash, "synced_bytes": data,
                    "gist": remote, "forced": False}
        if not force:
            base_hash = self.opened_bases.get(key) or self._cache_base(gid, name)
            if base_hash is None or remote_hash != base_hash:
                return {"kind": "conflict",
                        "message": ("远端在你上次同步之后又被修改，未自动覆盖。"
                                    "请选择「覆盖远端」「放弃本地」或「取消」。"),
                        "remote_hash": remote_hash, "remote_bytes": remote_data}
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return {"kind": "error", "error_kind": "encoding",
                    "message": "本地缓存文件不是有效的 UTF-8 文本，无法写回 GitHub Gist。本地修改仍保留。"}
        try:
            res = github_request_json(base, token, gist_path, "PATCH",
                                      {"files": {name: {"content": text}}})
        except GistError as exc:
            return self._sync_error_result(exc)
        if not isinstance(res, dict):
            return {"kind": "error", "error_kind": "response",
                    "message": "GitHub API 返回了意外的数据结构；无法确认是否已写入，请重试同步。"}
        return {"kind": "ok", "message": "已同步到 GitHub。",
                "uploaded_sha": local_hash, "synced_bytes": data,
                "gist": res, "forced": bool(force)}

    def _apply_sync_result_locked(self, key: str, gid: str, name: str,
                                  result: dict) -> None:
        if key not in self._sync_records:
            return
        kind = result.get("kind")
        if kind == "ok":
            gist = result.get("gist")
            if isinstance(gist, dict):
                self._remember_synced_gist(gid, gist)
            uploaded_sha = result.get("uploaded_sha")
            if isinstance(uploaded_sha, str) and uploaded_sha:
                self.opened_bases[key] = uploaded_sha
            data = result.get("synced_bytes")
            if isinstance(data, (bytes, bytearray)):
                self.record_cache_base(gid, name, bytes(data))
            message = ("已用本地版本覆盖远端并同步到 GitHub。"
                       if result.get("forced") else str(result.get("message") or "已同步到 GitHub。"))
            self._sync_set_locked(key, gid, name, "synced", message)
            return
        if kind == "conflict":
            conflict = {
                "remote_hash": result.get("remote_hash"),
                "remote_bytes": result.get("remote_bytes"),
                "base": self.opened_bases.get(key) or self._cache_base(gid, name),
            }
            self._sync_set_locked(key, gid, name, "conflict",
                                  str(result.get("message") or ""),
                                  conflict=conflict)
            return
        if kind == "blocked":
            self._sync_set_locked(key, gid, name, "blocked",
                                  str(result.get("message") or ""),
                                  error_kind="readonly")
            return
        self._sync_set_locked(key, gid, name, "error",
                              str(result.get("message") or "同步失败。"),
                              error_kind=str(result.get("error_kind") or "error"))

    def on_document_saved(self, path: str) -> None:
        """winc/documentSaved: the editor wrote `path` to disk (Ctrl+S)."""
        key = normalize_path(path)
        target = self.opened.get(key)
        if target is None:
            return
        gid, name = target
        # A new save supersedes any earlier banner (for example an old
        # read-only/local notice); progress lives in the sync block.
        self.notice = None
        self.notice_tone = "success"
        if not self.auto_sync_enabled():
            with self._sync_cond:
                self._sync_set_locked(
                    key, gid, name, "local",
                    "已保存到本地缓存；「保存时自动同步 GitHub」已关闭，点「立即同步」写回 GitHub。")
            self.render()
            self.update_status()
            return
        reason = self.readonly.get(key)
        if reason:
            with self._sync_cond:
                self._sync_set_locked(
                    key, gid, name, "blocked",
                    f"只读：{reason}。本地修改不会写回 GitHub。",
                    error_kind="readonly")
            self.render()
            self.update_status()
            return
        self._enqueue_sync(key, gid, name)
        self.render()
        self.update_status()

    def _discard_local_changes(self, key: str, gid: str, name: str,
                               remote_bytes: bytes) -> None:
        try:
            self.write_cache_bytes(gid, name, remote_bytes)
            self.record_cache_base(gid, name, remote_bytes)
        except OSError as exc:
            self.error = f"无法把远端版本写回本地缓存：{exc}"
            return
        self.opened_bases[key] = file_sha256(remote_bytes)
        self.readonly.pop(key, None)
        with self._sync_cond:
            self._sync_seq[key] = self._sync_seq.get(key, 0) + 1
            self._sync_force.pop(key, None)
            self._sync_queued.discard(key)
            try:
                self._sync_queue.remove(key)
            except ValueError:
                pass
            if key in self._sync_records:
                self._sync_set_locked(
                    key, gid, name, "synced",
                    "已放弃本地修改，本地缓存已恢复为 GitHub 上的版本。"
                    "如编辑器仍显示旧内容，请关闭该标签后重新打开。")
            self._sync_cond.notify_all()
        self.error = None
        self.notice_tone = "info"
        self.notice = (f"已放弃 {name} 的本地修改，本地缓存已恢复为 GitHub 上的版本；"
                       "如编辑器仍显示旧内容，请关闭标签后重新打开。")

    def _cancel_sync(self, key: str, gid: str, name: str) -> None:
        with self._sync_cond:
            self._sync_seq[key] = self._sync_seq.get(key, 0) + 1
            self._sync_force.pop(key, None)
            self._sync_queued.discard(key)
            try:
                self._sync_queue.remove(key)
            except ValueError:
                pass
            self._sync_set_locked(
                key, gid, name, "unsynced",
                "已取消同步：本地修改仍保留，远端未被覆盖。需要时可点「重试同步」。")
            self._sync_cond.notify_all()
        self.notice_tone = "info"
        self.notice = f"已取消同步 {name}：本地修改仍保留，远端未被覆盖。"

    def _on_sync_click(self, node_id: str) -> None:
        parts = node_id.split(":")
        if len(parts) != 3 or parts[0] != "sync":
            return
        action, raw_sid = parts[1], parts[2]
        try:
            sid = int(raw_sid)
        except ValueError:
            return
        with self._sync_cond:
            key = self._sync_keys.get(sid)
            rec = self._sync_records.get(key) if key else None
            if rec is None:
                return
            gid, name, state = rec["gid"], rec["name"], rec["state"]
            conflict = dict(rec["conflict"]) if isinstance(rec.get("conflict"), dict) else None
        if action == "retry":
            self._enqueue_sync(key, gid, name, refresh_token=True)
        elif action == "overwrite":
            if state == "conflict":
                self._enqueue_sync(key, gid, name, force=True)
        elif action == "discard":
            remote_bytes = conflict.get("remote_bytes") if conflict else None
            if state == "conflict" and isinstance(remote_bytes, (bytes, bytearray)):
                self._discard_local_changes(key, gid, name, bytes(remote_bytes))
        elif action == "cancel":
            self._cancel_sync(key, gid, name)
        self.render()

    def action_sync_current(self) -> None:
        """Manual "立即同步 / 重试同步": sync the saved cache file to GitHub."""
        ed = self.get_editor()
        if ed is None:
            self.error = "没有可读取的编辑器文档。请先从 WincGists 打开一个 Gist 文件。"
            self.render()
            return
        text = ed.get("text")
        if not isinstance(text, str):
            self.error = "当前编辑器没有文本内容。"
            self.render()
            return
        path = ed.get("path")
        target = self.opened.get(normalize_path(path)) if isinstance(path, str) and path else None
        if target is None:
            # Never fall back to the last opened Gist: that would upload the
            # contents of an unrelated editor buffer into the wrong file.
            self.error = ("当前编辑器不是从 WincGists 打开的 Gist 缓存文件。请先从 WincGists "
                          "列表或详情里打开一个 Gist 文件，编辑并按 Ctrl+S 保存即可自动同步。")
            self.render()
            return
        gid, name = target
        key = normalize_path(path)
        if self.view == "detail" and self.current_id and gid != self.current_id:
            self.error = (f"当前编辑器属于另一个 Gist（{gid[:8]}…），不是正在查看的 Gist。"
                          "请回到该 Gist 的详情页再点同步。")
            self.render()
            return
        reason = self.readonly.get(key)
        if reason:
            with self._sync_cond:
                self._sync_set_locked(
                    key, gid, name, "blocked",
                    f"只读：{reason}。本地修改不会写回 GitHub。",
                    error_kind="readonly")
            self.error = (f"{name} 当前为只读：{reason}。"
                          "不完整的内容不会写回 GitHub；请在 GitHub 网页上编辑。")
            self.render()
            return
        if self.editor_has_unsaved_changes(self.cache_path(gid, name)):
            self.error = ("编辑器里还有未保存的修改。请先在编辑器按 Ctrl+S 保存"
                          "（保存后会自动同步到 GitHub），再点同步。")
            self.render()
            return
        self.error = None
        self.notice = None
        self._enqueue_sync(key, gid, name, refresh_token=True)
        self.render()

    def action_add_editor_file(self) -> None:
        if not self.current:
            return
        ed = self.get_editor()
        if ed is None:
            self.error = "没有可读取的编辑器文档。请先打开或新建一个文件。"
            self.render()
            return
        text = ed.get("text")
        if not isinstance(text, str):
            text = ""
        default_name = ""
        p = ed.get("path")
        if isinstance(p, str) and p:
            default_name = os.path.basename(p)
        if not default_name:
            default_name = "untitled.txt"
        name = self.ask_input("把这个编辑器内容添加为 Gist 文件 — 文件名", default_name,
                              "例如 notes.md")
        if name is None:
            return
        name = name.strip()
        if not name:
            self.error = "文件名不能为空。"
            self.render()
            return
        gid = str(self.current.get("id") or self.current_id or "")
        existing = (self.current.get("files") or {})
        if isinstance(existing, dict) and name in existing:
            pick = self.ask_pick(
                f"Gist 中已有文件 {name}",
                [
                    {"label": "取消，换一个文件名"},
                    {"label": f"用编辑器内容替换已有文件 {name}",
                     "detail": "该文件在 GitHub 上的现有内容会被覆盖"},
                ],
                0,
            )
            if pick != 1:
                return
        self.loading = True
        self.error = None
        self.render()
        try:
            res = self.api("/gists/" + urllib.parse.quote(gid, safe=""), "PATCH",
                           {"files": {name: {"content": text}}})
            if isinstance(res, dict):
                self._remember_synced_gist(gid, res)
            data = text.encode("utf-8")
            self.write_cache_bytes(gid, name, data)
            self.record_cache_base(gid, name, data)
            for k, (og, oname) in list(self.opened.items()):
                if og == gid and oname == name:
                    self.opened_bases[k] = file_sha256(data)
                    self.readonly.pop(k, None)
            self.notice = f"已写入文件 {name}。"
        except GistError as exc:
            self.error = str(exc)
        finally:
            self.loading = False
            self.render()

    def action_delete_file(self, index: int) -> None:
        items = self._file_items()
        if index < 0 or index >= len(items) or not self.current:
            return
        name = items[index][0]
        pick = self.ask_pick(
            f"删除文件 {name}？",
            [{"label": "取消"}, {"label": f"确认删除文件 {name}"}],
            0,
        )
        if pick != 1:
            return
        gid = str(self.current.get("id") or self.current_id or "")
        self.loading = True
        self.error = None
        self.render()
        try:
            res = self.api("/gists/" + urllib.parse.quote(gid, safe=""), "PATCH",
                           {"files": {name: None}})
            if isinstance(res, dict):
                self._remember_synced_gist(gid, res)
            meta = self.load_cache_meta(gid)
            if meta["files"].pop(name, None) is not None:
                self.save_cache_meta(gid, meta)
            for k, (og, oname) in list(self.opened.items()):
                if og == gid and oname == name:
                    self.opened.pop(k, None)
                    self.opened_bases.pop(k, None)
                    self.readonly.pop(k, None)
            self.notice = f"已从 Gist 删除文件 {name}。"
        except GistError as exc:
            self.error = str(exc)
        finally:
            self.loading = False
            self.render()

    def action_delete_gist(self) -> None:
        if not self.current:
            return
        gid = str(self.current.get("id") or self.current_id or "")
        desc = str(self.current.get("description") or "(无描述)")
        pick = self.ask_pick(
            "删除 Gist（不可恢复）",
            [{"label": "取消"},
             {"label": "确认删除此 Gist", "detail": desc[:120]}],
            0,
        )
        if pick != 1:
            return
        self.loading = True
        self.error = None
        self.render()
        try:
            self.api("/gists/" + urllib.parse.quote(gid, safe=""), "DELETE")
            self.gists = [g for g in self.gists if g.get("id") != gid]
            self._forget_detail(gid)
            self.current = None
            self.current_id = None
            self.view = "list"
            self.notice = "Gist 已删除。"
        except GistError as exc:
            self.error = str(exc)
        finally:
            self.loading = False
            self.render()

    def action_fork(self) -> None:
        if not self.current:
            return
        gid = str(self.current.get("id") or self.current_id or "")
        self.loading = True
        self.error = None
        self.render()
        try:
            res = self.api("/gists/" + urllib.parse.quote(gid, safe="") + "/forks", "POST", {})
            if isinstance(res, dict) and res.get("id"):
                self.current = res
                self.current_id = str(res.get("id"))
                self._remember_detail(res)
                self.notice = "已 Fork 成新的 Gist；现在显示的是 Fork 后的版本。"
            else:
                self.notice = "已发送 Fork 请求。"
        except GistError as exc:
            self.error = str(exc)
        finally:
            self.loading = False
            self.render()

    def _create_gist_from_text(self, text: str, default_name: str,
                               default_description: str) -> None:
        description = self.ask_input("新建 Gist — 描述（可留空）", default_description[:80],
                                     "一句话描述这个 Gist")
        if description is None:
            return
        pick = self.ask_pick(
            "新建 Gist — 可见性",
            [
                {"label": "Secret Gist（仅链接可访问）", "detail": "默认；不出现在个人主页或搜索中，但知道链接的人可以访问"},
                {"label": "Public Gist（公开）", "detail": "任何人都可以看到并搜索到"},
            ],
            0,
        )
        if pick is None:
            return
        name = self.ask_input("新建 Gist — 文件名", default_name, "例如 notes.md")
        if name is None:
            return
        name = name.strip()
        if not name:
            self.error = "文件名不能为空。"
            self.render()
            return
        self.loading = True
        self.error = None
        self.render()
        try:
            res = self.api("/gists", "POST", {
                "description": description,
                "public": pick == 1,
                "files": {name: {"content": text}},
            })
            if isinstance(res, dict) and res.get("id"):
                self.current = res
                self.current_id = str(res.get("id"))
                self.view = "detail"
                self.notice = "Gist 已创建。"
                self.loaded = False
                self.loading = False
                self.reload_gists()
                return
            raise GistError("GitHub API 未返回新 Gist 的 id")
        except GistError as exc:
            self.error = str(exc)
        finally:
            self.loading = False
        self.render()

    def action_new_from_editor(self) -> None:
        ed = self.get_editor()
        if ed is None:
            self.error = "没有可读取的编辑器文档。请先在 Winc 里打开或新建一个文件。"
            self.render()
            return
        text = ed.get("text")
        if not isinstance(text, str):
            text = ""
        if not text.strip():
            self.error = "当前编辑器是空的，无法用它新建 Gist。"
            self.render()
            return
        p = ed.get("path")
        default_name = os.path.basename(p) if isinstance(p, str) and p else "snippet.txt"
        if not default_name:
            default_name = "snippet.txt"
        self._create_gist_from_text(text, default_name, _first_line(text))

    def action_new_from_selection(self) -> None:
        ed = self.get_editor()
        if ed is None:
            self.error = "没有可读取的编辑器文档。请先在 Winc 里选中一段文字。"
            self.render()
            return
        text = selected_text(ed)
        if not text.strip():
            self.error = "当前没有选中文字。请先选中要保存到 Gist 的内容。"
            self.render()
            return
        path = ed.get("path")
        if isinstance(path, str) and path:
            stem, ext = os.path.splitext(os.path.basename(path))
            default_name = f"{stem or 'selection'}-selection{ext or '.txt'}"
        else:
            default_name = "selection.txt"
        self._create_gist_from_text(text, default_name, _first_line(text))

    def action_quick_open(self) -> None:
        if not self.get_token():
            self.error = "请先通过 GitHub 登录或配置 Token。"
            self.view = "list"
            self.render()
            return
        if not self.loaded:
            self.reload_gists()
        if not self.gists:
            self.error = "没有可打开的 Gist。"
            self.update_status()
            self.render()
            return
        items: list[dict] = []
        for gist in self.gists:
            desc = gist.get("description")
            files = gist.get("files") or {}
            names = " ".join(list(files.keys())[:3]) if isinstance(files, dict) else ""
            label = _plain_pick_text(desc)
            detail = _plain_pick_text(names or gist.get("id") or "")
            items.append({
                "label": label,
                "detail": detail,
            })
        index = self.ask_pick("快速打开 Gist", items, 0)
        if index is None:
            return
        gist = self.gists[index]
        gid = str(gist.get("id") or "")
        if not gid:
            return
        self.open_gist(gid)
        if self.view == "detail" and self.current and self._file_items():
            self.action_open_file(0)

    def update_status(self) -> None:
        """Publish a compact status-bar item and sidebar badge."""
        # Never trigger the host's winc/getSecret or OAuth refresh here: this
        # is only a best-effort status decoration and must not reorder the
        # page's visible render or turn an idle status repaint into an RPC.
        cached = self._token if self._token is not UNSET else None
        has_token = bool(cached) or bool(self._token_kind) or bool(self.settings.get(TOKEN_KEY))
        with self._auth_lock:
            if self._oauth_flow is not None:
                has_token = False
        sync_rec: dict | None = None
        if self.error:
            text = "WinGists !"
            badge: Any = True
            tooltip = self.error[:160]
        else:
            # A cloud-save result is the most useful thing the bar can show:
            # keep it visible while the page reloads, the sidebar is closed,
            # or a save failed because the login is missing/expired.
            sync_rec = self._latest_sync_record()
            if sync_rec is not None:
                text = _sync_status_bar_text(sync_rec)
                tooltip = _sync_status_bar_tooltip(sync_rec)
                badge = True if sync_rec.get("state") in ("conflict", "error") else None
            elif not has_token:
                text = "WinGists —"
                badge = None
                tooltip = "尚未登录"
            elif self.loading:
                text = "WinGists …"
                badge = None
                tooltip = "正在加载"
            elif self.loaded:
                text = f"WinGists {len(self.gists)}"
                # winc/setBadge renders any non-zero number as a dot.  Gist count
                # is inventory, not an unread/attention signal, so keep the
                # sidebar icon clean once loading has finished.
                badge = None
                tooltip = f"{len(self.gists)} 个 Gist（点击快速打开）"
            else:
                text = "WinGists"
                badge = None
                tooltip = "点击快速打开"
        try:
            self.rpc.notify("winc/setStatus", {
                "id": "wincgists",
                "text": text,
                "tooltip": tooltip,
                "align": "left",
            })
            self.rpc.notify("winc/setBadge", {
                "page": PAGE_ID,
                "badge": badge,
                "tooltip": tooltip,
            })
        except RpcError:
            pass

    # ---- input dispatch -------------------------------------------------

    def on_click(self, node_id: str) -> None:
        self.notice = None
        self.notice_tone = "success"
        if node_id.startswith("sync:"):
            self._on_sync_click(node_id)
            return
        if node_id == "nav:oauth_login":
            self.action_oauth_login()
            return
        if node_id == "nav:copy_oauth_code":
            self.action_copy_oauth_code()
            return
        if node_id == "nav:oauth_cancel":
            self.action_oauth_cancel()
            return
        if node_id == "nav:oauth_logout":
            self.action_oauth_logout()
            return
        if node_id == "nav:refresh":
            self.reload_gists()
            return
        if node_id == "nav:reload_token":
            self.get_token(reset=True)
            self.auto_attempted = True
            self.reload_gists()
            return
        if node_id == "nav:search":
            value = self.ask_input("搜索 Gist", self.query, "按描述或文件名筛选，留空清除筛选")
            if value is None:
                return
            self.query = value.strip()
            self.view = "list"
            self.render()
            return
        if node_id == "nav:new":
            self.action_new_from_editor()
            return
        if node_id.startswith("gist:"):
            self.open_gist(node_id[len("gist:"):])
            return
        if node_id.startswith("treedetail:"):
            gid = node_id[len("treedetail:"):]
            if gid:
                self.open_gist(gid)
            return
        if node_id.startswith("treefile:"):
            payload = node_id[len("treefile:"):]
            gid, _, raw_index = payload.rpartition(":")
            try:
                index = int(raw_index)
            except ValueError:
                return
            if gid and index >= 0:
                self.action_open_tree_file(gid, index)
            return
        if node_id.startswith("treeraw:"):
            gid = node_id[len("treeraw:"):]
            if gid:
                self.action_pick_raw_url(gid)
            return
        if node_id == "detail:back":
            self.view = "list"
            self.show_more = False
            self.error = None
            self.render()
            return
        if node_id == "detail:more":
            self.show_more = not self.show_more
            self.render()
            return
        if node_id == "detail:refresh":
            if self.current_id:
                self.open_gist(self.current_id, force=True)
            return
        if node_id == "detail:sync":
            self.action_sync_current()
            return
        if node_id == "detail:addfile":
            self.action_add_editor_file()
            return
        if node_id == "detail:delete":
            self.action_delete_gist()
            return
        if node_id == "detail:fork":
            self.action_fork()
            return
        if node_id.startswith("openfile:"):
            try:
                self.action_open_file(int(node_id.split(":", 1)[1]))
            except ValueError:
                pass
            return
        if node_id.startswith("rawfile:"):
            try:
                self.action_copy_raw_url(int(node_id.split(":", 1)[1]))
            except ValueError:
                pass
            return
        if node_id.startswith("deletefile:"):
            try:
                self.action_delete_file(int(node_id.split(":", 1)[1]))
            except ValueError:
                pass
            return

    def on_action(self, name: str) -> None:
        self.notice = None
        self.notice_tone = "success"
        if name in ("new", "newfromeditor"):
            self.action_new_from_editor()
        elif name == "newfromselection":
            self.action_new_from_selection()
        elif name == "quickopen":
            self.action_quick_open()
        elif name == "refresh":
            self.reload_gists()
        self.update_status()

    # ---- rendering ------------------------------------------------------

    def build_list_nodes(self) -> list[dict]:
        nodes: list[dict] = [h(PLUGIN_NAME), t("GitHub Gist · 浏览、搜索与编辑", muted=True)]
        if self.notice:
            nodes.append(t(self.notice, tone=self.notice_tone))
        if self.error:
            nodes.append(t(self.error, tone="error"))

        token = self.get_token()
        if self.auth_error:
            nodes.append(t(self.auth_error, tone="error"))

        with self._auth_lock:
            flow = dict(self._oauth_flow) if self._oauth_flow is not None else None
        if flow:
            nodes.append(sep())
            nodes.append(h("通过 GitHub 登录"))
            nodes.append(t("请在 GitHub 授权页输入下面的一次性用户码："))
            nodes.append(row([
                code_block(str(flow.get("user_code") or ""), "text"),
                btn("nav:copy_oauth_code", "复制授权码", compact=True,
                    tooltip="把一次性授权码复制到剪贴板"),
            ]))
            nodes.append(link("打开 GitHub 授权页 ↗", str(flow.get("verification_uri") or "")))
            nodes.append(t("浏览器没有自动打开时，请手动在地址栏输入下面的链接："))
            nodes.append(code_block(str(flow.get("verification_uri") or ""), "text"))
            nodes.append(t("进入页面后输入上面的一次性用户码，并确认授权 WincGists。", muted=True))
            remaining = max(0, int(float(flow.get("deadline", time.time())) - time.time()))
            nodes.append(t(f"正在等待你完成授权（约 {max(1, (remaining + 59) // 60)} 分钟内有效）…",
                           muted=True))
            nodes.append(btn("nav:oauth_cancel", "取消登录"))
            return nodes

        if not token:
            nodes.append(sep())
            nodes.append(h("通过 GitHub 登录"))
            nodes.append(t("点击下面的按钮，在浏览器中完成 GitHub Device Flow 授权；不需要在插件里输入密码或 Client Secret。"))
            nodes.append(btn("nav:oauth_login", "通过 GitHub 登录", primary=True))
            if os.name == "nt":
                nodes.append(t("登录凭据使用 Windows DPAPI 加密后保存在本机，只有当前 Windows 用户能解密。",
                               muted=True))
            else:
                nodes.append(t("登录凭据保存在仅当前系统用户可读的文件中。", muted=True))
            nodes.append(sep())
            nodes.append(t("也可以使用 Personal Access Token（GitHub Token）："))
            nodes.append(t("1. 打开 GitHub → Settings → Developer settings → Personal access tokens，创建一个带 gist 权限的 token。"))
            nodes.append(link("打开创建 Token 的页面 ↗", TOKEN_HELP_URL))
            nodes.append(t("2. 在 Winc 的 设置 → 插件 → WincGists 中填写 githubToken。", muted=True))
            nodes.append(btn("nav:reload_token", "我已配置 Token，重新检查"))
            return nodes

        if self._token_kind == "oauth":
            login = ""
            if isinstance(self._oauth_record, dict) and isinstance(self._oauth_record.get("login"), str):
                login = self._oauth_record["login"]
            nodes.append(row([
                t(f"已登录 GitHub：{login}" if login else "已登录 GitHub。", tone="success"),
                btn("nav:oauth_logout", "退出", compact=True, tooltip="退出 GitHub 登录"),
            ]))
        else:
            nodes.append(t("已通过 Personal Access Token 连接 GitHub。", muted=True))

        nodes.append(row([
            btn("nav:refresh", "刷新", compact=True),
            btn("nav:search", "搜索", compact=True),
            btn("nav:new", "新建 Gist", primary=True, tooltip="用当前编辑器内容新建 Gist"),
        ]))
        if self.query:
            nodes.append(t(f"筛选：「{self.query}」", muted=True))
        save_controls = self._save_control_nodes()
        if save_controls:
            nodes.extend(save_controls)
            if self.last_opened:
                nodes.append(t(f"当前文件：{self.last_opened[1]}", muted=True))
        nodes.extend(self._sync_status_nodes())

        if self.loading:
            nodes.append(t("正在从 GitHub 加载 …"))
            return nodes
        if not self.loaded:
            nodes.append(t("尚未加载。点「刷新」开始。", muted=True))
            return nodes

        q = self.query.lower()
        shown = []
        for g in self.gists:
            files = g.get("files") or {}
            names = " ".join(files.keys()) if isinstance(files, dict) else ""
            hay = f"{g.get('description') or ''}\n{names}".lower()
            if not q or q in hay:
                shown.append(g)
        nodes.append(t(f"共 {len(shown)} 个 Gist（已加载 {len(self.gists)} 个）", muted=True))
        if not shown:
            nodes.append(t("没有匹配的 Gist。" if self.query else "还没有 Gist。点「新建 Gist」。"))
            return nodes

        tree_items: list[dict] = []
        for g in shown:
            gid = str(g.get("id") or "")
            files = g.get("files") or {}
            try:
                count = len(files)
            except TypeError:
                count = 0
            desc = " ".join(str(g.get("description") or "").split()) or "(无描述)"
            date = _format_gist_relative_time(g.get("updated_at"))
            parts = [f"{count} 个文件"]
            if g.get("public"):
                parts.insert(0, "公开")
            if date:
                parts.append(date)
            children: list[dict] = []
            for i, (name, gist_file) in enumerate(self._file_items_for(g)):
                size = gist_file.get("size")
                children.append({
                    "id": f"treefile:{gid}:{i}",
                    "text": name,
                    "file": name,
                    **({"detail": f"{size} B"} if isinstance(size, int) else {}),
                })
            children.append({
                "id": f"treeraw:{gid}",
                "text": "复制 RAW 链接…",
                "detail": "选择文件",
            })
            children.append({
                "id": f"treedetail:{gid}",
                "text": "详情与操作",
                "detail": "打开",
            })
            tree_items.append({
                "id": f"treegist:{gid}",
                "text": desc,
                "detail": " · ".join(parts),
                "items": children,
                "expanded": False,
            })
        # Winc paints a top-level `tree` edge-to-edge across a docked page
        # (`full = x == 0 && width == page width`), while every other node
        # stays in the centered text column.  In a wide window that made the
        # list jump to the far left.  Wrapping it in a flush box gives the
        # tree the column's inner width, so it stays aligned with the header
        # at every window size and keeps the normal hover pill inset.
        nodes.append({
            "type": "box",
            "style": "flush",
            "direction": "column",
            "children": [{"type": "tree", "id": "gist-tree", "items": tree_items}],
        })
        if len(self.gists) >= MAX_GISTS:
            nodes.append(t("仅加载了前 100 个 Gist（GitHub API 分页上限）。", muted=True))
        return nodes

    def _save_control_nodes(self) -> list[dict]:
        """Quiet current-file hint; sync state and actions live below it."""
        if not self.last_opened:
            return []
        gid, name = self.last_opened
        if self.view == "detail" and self.current_id and gid != self.current_id:
            return []
        key = normalize_path(str(self.cache_path(gid, name)))
        reason = self.readonly.get(key)
        rec = self.sync_status(key)
        state = rec.get("state") if rec else None
        if reason and rec is None:
            return [t(f"只读，未启用同步：{reason}。", tone="warning")]
        if rec is None:
            return [t(f"当前文件：{name} · 在编辑器按 Ctrl+S 保存会自动同步到 GitHub。",
                      muted=True)]
        # Once a record exists, _sync_status_nodes owns the persistent
        # status line and any needed action button (retry/overwrite/etc.).
        # Keeping a second manual-sync button here produced duplicates and
        # left a primary "立即同步" visible even when everything was synced.
        return []

    def _sync_status_nodes(self, gid: str | None = None) -> list[dict]:
        """Status line and action buttons for files with unfinished sync work."""
        with self._sync_cond:
            records = [dict(r) for r in self._sync_records.values()]
        if gid is not None:
            records = [r for r in records if r.get("gid") == gid]
        elif self.last_opened:
            current_key = normalize_path(str(self.cache_path(*self.last_opened)))
            records = [
                r for r in records
                if r.get("key") == current_key
                or r.get("state") in ("conflict", "error")
            ]
        if not records:
            return []
        order = {"conflict": 0, "error": 1, "blocked": 2, "syncing": 3,
                 "pending": 4, "local": 5, "unsynced": 6, "synced": 7}
        records.sort(key=lambda r: (order.get(r.get("state"), 9),
                                    -float(r.get("at") or 0)))
        nodes: list[dict] = []
        for rec in records:
            state = str(rec.get("state") or "")
            label, tone = _sync_page_status(rec)
            name = str(rec.get("name") or "")
            message = str(rec.get("message") or "")
            head = f"{name} · {label}"
            clock = _status_clock(rec.get("at"))
            if state not in ("pending", "syncing") and clock:
                head += f" · {clock}"
            # For finished states the label already names the outcome; for
            # in-flight states the message is just longer boilerplate.  Only
            # append the message when it adds real detail (errors, conflicts).
            if state in ("synced", "pending", "syncing"):
                message = ""
            line = head + (f"：{message}" if message else "")
            nodes.append(t(line, tone=tone))
            sid = rec.get("sid")
            if not isinstance(sid, int):
                continue
            if state == "conflict":
                nodes.append(row([
                    btn(f"sync:overwrite:{sid}", "覆盖远端", primary=True,
                        tooltip="用本地缓存版本覆盖 GitHub 上的版本（远端的新修改会丢失）"),
                    btn(f"sync:discard:{sid}", "放弃本地", compact=True,
                        tooltip="丢弃本地修改，把本地缓存恢复为 GitHub 上的版本"),
                    btn(f"sync:cancel:{sid}", "取消", compact=True,
                        tooltip="保留本地修改，不覆盖远端；之后可点「重试同步」"),
                ]))
            elif state == "error":
                nodes.append(btn(f"sync:retry:{sid}", "重试同步", compact=True,
                                 tooltip="重新读取本地缓存并同步到 GitHub"))
            elif state in ("local", "unsynced"):
                nodes.append(btn(f"sync:retry:{sid}", "立即同步", compact=True,
                                 tooltip="把已保存的本地缓存同步到 GitHub"))
        return nodes

    def build_detail_nodes(self) -> list[dict]:
        g = self.current or {}
        nodes: list[dict] = []
        if self.notice:
            nodes.append(t(self.notice, tone=self.notice_tone))
        if self.error:
            nodes.append(t(self.error, tone="error"))
        if not g:
            nodes.append(t("没有选中的 Gist。"))
            nodes.append(btn("detail:back", "← 返回列表"))
            return nodes

        desc = str(g.get("description") or "(无描述)").strip() or "(无描述)"
        nodes.append(h(desc))
        meta = ("公开" if g.get("public") else "Secret · 仅链接可访问") + f" · {len(self._file_items())} 个文件"
        updated_label = _format_gist_time(g.get("updated_at"))
        if updated_label:
            meta += " · 更新于 " + updated_label
        nodes.append(t(meta, muted=True))
        html_url = g.get("html_url")
        if isinstance(html_url, str) and html_url:
            nodes.append(link("在 GitHub 上查看 ↗", html_url))
        nodes.append(sep())
        nodes.append(row([
            btn("detail:back", "← 列表", compact=True, tooltip="返回 Gist 列表"),
            btn("detail:refresh", "刷新", compact=True),
            btn("detail:more", "收起更多" if self.show_more else "更多操作", compact=True),
        ]))
        save_controls = self._save_control_nodes()
        if save_controls:
            nodes.extend(save_controls)
        else:
            nodes.append(t("点击文件卡片在 Winc 中打开；在编辑器里按 Ctrl+S 保存会自动同步到 GitHub。", muted=True))
        nodes.extend(self._sync_status_nodes(self.current_id))
        if self.loading:
            nodes.append(t("正在加载 Gist 详情 …"))

        items = self._file_items()
        if not items:
            nodes.append(t("正在加载 …" if self.loading else "这个 Gist 没有文件。"))
            return nodes
        for i, (name, f) in enumerate(items):
            size = f.get("size")
            language = f.get("language") or ""
            detail = language + (" · " if language and size is not None else "")
            if isinstance(size, int):
                detail += f"{size} bytes"
            children = [t(name, mono=True)]
            if detail:
                children.append(t(detail, muted=True))
            if f.get("truncated"):
                children.append(t("GitHub API 返回的内容被截断（超过 1 MB）", tone="warning"))
            # 整个文件卡片都是打开目标；右侧只额外保留复制 RAW 链接。
            raw_url = f.get("raw_url")
            if isinstance(raw_url, str) and raw_url.strip():
                nodes.append(row([
                    card(children, click_id=f"openfile:{i}", grow=True),
                    btn(f"rawfile:{i}", "复制 RAW 链接", compact=True,
                        tooltip=f"复制 {name} 的 GitHub RAW 链接"),
                ]))
            else:
                nodes.append(card(children, click_id=f"openfile:{i}"))

        if self.show_more:
            nodes.append(sep())
            nodes.append(h("更多操作"))
            nodes.append(t("从当前编辑器添加内容", muted=True))
            nodes.append(btn("detail:addfile", "添加当前编辑器为新文件"))
            nodes.append(row([
                btn("detail:fork", "Fork 到我的账号"),
                btn("detail:delete", "删除此 Gist"),
            ]))
            if items:
                nodes.append(t("删除 Gist 中的文件（不可恢复）", muted=True))
                for i, (name, _f) in enumerate(items):
                    nodes.append(btn(f"deletefile:{i}", f"删除 {name}", compact=True))
        return nodes

    def build_nodes(self) -> list[dict]:
        if self.view == "detail" and self.current is not None:
            return self.build_detail_nodes()
        return self.build_list_nodes()

    def render(self) -> None:
        if not self.tabs:
            return
        try:
            nodes = self.build_nodes()
        except Exception as exc:  # make the UI show a problem rather than wedging
            traceback.print_exc(file=sys.stderr)
            nodes = [h(PLUGIN_NAME), t(f"页面渲染出错：{exc}", tone="error")]
        # Ask Winc for its wide page column: this raises the host's cap from
        # 720 to 1200 logical pixels, but Winc still centers that column
        # (`page_column` in plugin_page.rs).  It fills the pane only while
        # the pane is at most 1264px wide; true left alignment would need a
        # host-side change, as the page protocol has no alignment option.
        self.rpc.notify("winc/render", {"page": PAGE_ID, "nodes": nodes, "width": "wide"})
        self.update_status()

    # ---- main loop ------------------------------------------------------

    def handle(self, method: str, params: dict) -> bool:
        """Returns False to stop the loop."""
        if method == "winc/exit":
            with self._auth_lock:
                flow = self._oauth_flow
                if flow is not None:
                    flow["cancel"].set()
                    self._oauth_flow = None
            return False
        if method == "winc/initialize":
            settings = params.get("settings")
            self.settings = settings if isinstance(settings, dict) else {}
            self._token = UNSET
            self._token_kind = None
            self._oauth_client = None
            self._reset_sync(clear_records=True)
            self._clear_detail_prefetch()
            self.update_status()
            return True
        if method == "winc/settingsChanged":
            old = self.settings if isinstance(self.settings, dict) else {}
            settings = params.get("settings")
            self.settings = settings if isinstance(settings, dict) else {}
            # Toggling autoSyncOnSave must not log the user out or drop the
            # list; only credential / API-base changes invalidate state.
            if any(old.get(k) != self.settings.get(k) for k in (TOKEN_KEY, API_BASE_KEY)):
                self._token = UNSET
                self._token_kind = None
                self._oauth_client = None
                self._clear_detail_prefetch()
                with self._auth_lock:
                    flow = self._oauth_flow
                    if flow is not None:
                        flow["cancel"].set()
                        self._oauth_flow = None
                self._reset_sync(clear_records=True)
                # Credentials or API base may have changed: drop stale data.
                self.loaded = False
                self.gists = []
                self.current = None
                self.current_id = None
                self.view = "list"
                self.auto_attempted = False
                if self.tabs and self.get_token():
                    self.auto_attempted = True
                    self.reload_gists()
                    return True
            self.render()
            self.update_status()
            return True
        if method == "winc/pageOpened":
            tab = params.get("tab")
            if isinstance(tab, int):
                self.tabs.add(tab)
            if not self.loaded and not self.loading and not self.auto_attempted:
                self.auto_attempted = True
                if self.get_token():
                    self.reload_gists()
                    return True
            self.render()
            self.update_status()
            return True
        if method == "winc/pageClosed":
            tab = params.get("tab")
            if isinstance(tab, int):
                self.tabs.discard(tab)
            return True
        if method == "winc/click":
            # Tree clicks carry both the tree node id and the clicked item id.
            nid = params.get("item")
            if not isinstance(nid, str):
                nid = params.get("id")
            if isinstance(nid, str):
                self.on_click(nid)
            return True
        if method == "winc/documentSaved":
            # The host writes the editor buffer to the cache file on Ctrl+S
            # and then notifies the owning plugin with the absolute path.
            path = params.get("path")
            if isinstance(path, str) and path:
                self.on_document_saved(path)
            return True
        if method == "winc/statusClicked":
            self.action_quick_open()
            return True
        if method == "winc/action":
            name = params.get("action")
            if isinstance(name, str):
                self.on_action(name)
            return True
        if method == "winc/change":
            # Expanding a Gist moves its detail request to the front of the
            # background prefetch queue, so the first file click is instant
            # even if the initial prefetch is still walking the list.
            item = params.get("item")
            if (params.get("property") == "expanded"
                    and params.get("value") is True
                    and isinstance(item, str)
                    and item.startswith("treegist:")):
                self._prioritize_detail(item[len("treegist:"):])
            return True
        # winc/submit, winc/input, winc/key and future host
        # notifications: acknowledged by simply ignoring them.
        return True

    def run(self) -> None:
        while True:
            msg = self.rpc.pop_pending()
            if msg is None:
                msg = self.rpc.read_message()
            if msg is None:
                break
            method = msg.get("method")
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            try:
                if not isinstance(method, str):
                    continue
                if not self.handle(method, params):
                    break
            except Exception as exc:  # never let a bug kill the main process
                traceback.print_exc(file=sys.stderr)
                self.error = f"WincGists 内部错误：{exc}"
                try:
                    self.render()
                except Exception:
                    pass


def main() -> None:
    try:
        WincGistsApp().run()
    except KeyboardInterrupt:
        pass
    except BrokenPipeError:
        # Winc shut the pipe while we were writing: exit quietly.
        pass


if __name__ == "__main__":
    main()
