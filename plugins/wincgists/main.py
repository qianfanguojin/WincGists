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
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

PAGE_ID = "wincgists"
PLUGIN_NAME = "WincGists"
TOKEN_KEY = "githubToken"
API_BASE_KEY = "apiBase"
DEFAULT_API_BASE = "https://api.github.com"
REQUEST_TIMEOUT = 20.0
MAX_GISTS = 100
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
    "• 编辑完回到 WincGists，点「保存当前编辑器」。"
)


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
                        previous: dict | None = None) -> dict:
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
    return record


class GitHubOAuth:
    """Minimal GitHub OAuth Device Flow client (public client, no secret)."""

    def __init__(self, client_id: str, oauth_base: str, api_base: str = DEFAULT_API_BASE,
                 timeout: float = REQUEST_TIMEOUT) -> None:
        self.client_id = client_id
        self.oauth_base = oauth_base.rstrip("/")
        self.api_base = api_base.rstrip("/")
        self.timeout = timeout
        self._user_agent = "WincGists/0.2.0"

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
        return _oauth_token_record(payload)

    def refresh(self, refresh_token: str, previous: dict | None = None) -> dict:
        payload = self._token_request({
            "client_id": self.client_id,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        })
        return _oauth_token_record(payload, previous=previous)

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
    $operation = $launcher::LaunchUriAsync([Uri]'__WINC_GISTS_URL__')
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
    if os.name != "nt":
        return False
    uri_literal = url.replace("'", "''")
    script = _WINRT_OPEN_URI_PS.replace("__WINC_GISTS_URL__", uri_literal)
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    powershell = os.path.join(system_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        completed = subprocess.run(
            [
                powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-EncodedCommand", encoded,
            ],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=12, close_fds=True, creationflags=creationflags,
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
        self.last_opened: tuple[str, str] | None = None
        self.show_more = False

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

            token: str | None = None
            kind: str | None = None
            record = self._oauth_record if self._oauth_loaded else self._load_oauth_record()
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
            self._token = token
            self._token_kind = kind
            return token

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
                "User-Agent": "WincGists/0.2.0",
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
        except GistError as exc:
            self.error = str(exc)
        except Exception as exc:  # defensive: never crash the main loop
            self.error = f"加载 Gist 失败：{exc}"
        finally:
            self.loading = False
            self.render()
            self.update_status()

    def open_gist(self, gid: str) -> None:
        summary = next((g for g in self.gists if g.get("id") == gid), None)
        self.view = "detail"
        self.current_id = gid
        self.current = summary if isinstance(summary, dict) else {"id": gid}
        self.error = None
        self.show_more = False
        self.loading = True
        self.render()
        try:
            data = self.api("/gists/" + urllib.parse.quote(gid, safe=""))
            if isinstance(data, dict):
                self.current = data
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

    def get_editor(self) -> dict | None:
        try:
            res = self.rpc.request("winc/getEditor", {"text": True})
        except RpcError:
            return None
        return res if isinstance(res, dict) else None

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
            record = _oauth_token_record(payload)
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
                self.notice = (
                    "GitHub 授权成功，但登录凭据未能保存；本次会话仍可使用，退出 Winc 后需要重新登录。"
                    if storage_error else "GitHub 授权成功。"
                )
        except Exception as exc:
            self._oauth_finish_error(flow, "invalid_response", str(exc)[:200])
            return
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
        folder = CACHE_ROOT / safe_cache_name(gid)
        return folder / safe_cache_name(name)

    def write_cache_file(self, gid: str, name: str, gist_file: dict) -> Path:
        folder = CACHE_ROOT / safe_cache_name(gid)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / safe_cache_name(name)
        data = _decode_gist_file(gist_file)
        path.write_bytes(data)
        return path

    def _file_items(self) -> list[tuple[str, dict]]:
        files = (self.current or {}).get("files") or {}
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
        local_modified = False
        try:
            path = self.cache_path(gid, name)
            incoming = _decode_gist_file(gist_file)
            if path.exists() and path.read_bytes() != incoming:
                # A cache file can already contain edits the user has not yet
                # written back to GitHub (or a plugin reloaded while the editor
                # stayed open). Never overwrite those edits with the remote
                # copy just because the file card was clicked again.
                local_modified = True
            else:
                path = self.write_cache_file(gid, name, gist_file)
        except Exception as exc:
            self.error = f"无法写入缓存文件：{exc}"
            self.render()
            return
        self.opened[normalize_path(str(path))] = (gid, name)
        self.last_opened = (gid, name)

        if local_modified:
            self.notice = (f"检测到本地缓存 {name} 有未写回 Gist 的修改，已保留本地内容并打开。"
                           "编辑后回到此页点「保存当前编辑器」写回 GitHub。")
        elif gist_file.get("truncated"):
            self.notice = "该文件内容被 GitHub 截断，已打开的是截断内容；完整文件请在 GitHub 查看。"

        # winc/openFile is a notification (no JSON-RPC id); Winc answers
        # unknown requests with -32601. Only an optional line/column jump
        # returns a result.
        self.rpc.notify("winc/openFile", {"path": str(path), "view": "text"})
        if not self.notice:
            self.notice = f"已请求在 Winc 编辑器中打开 {name}。编辑后回到此页点「保存当前编辑器」。"
        self.render()

    def action_sync_current(self) -> None:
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
            self.error = ("当前编辑器不是从 WincGists 打开的 Gist 缓存文件。请先在 Gist 详情里"
                          "点击文件卡片打开，编辑后直接点「保存当前编辑器」。")
            self.render()
            return
        gid, name = target
        if self.current_id and gid != self.current_id:
            self.error = (f"当前编辑器属于另一个 Gist（{gid[:8]}…），不是正在查看的 Gist。"
                          "请回到该 Gist 的详情页再点保存。")
            self.render()
            return
        self.loading = True
        self.error = None
        self.render()
        try:
            res = self.api("/gists/" + urllib.parse.quote(gid, safe=""), "PATCH",
                           {"files": {name: {"content": text}}})
            if isinstance(res, dict):
                self.current = res
            self.notice = f"已把当前编辑器内容保存回 Gist 的 {name}。"
        except GistError as exc:
            self.error = str(exc)
        finally:
            self.loading = False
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
        self.loading = True
        self.error = None
        self.render()
        try:
            res = self.api("/gists/" + urllib.parse.quote(gid, safe=""), "PATCH",
                           {"files": {name: {"content": text}}})
            if isinstance(res, dict):
                self.current = res
            self.notice = f"已添加文件 {name}。"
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
                self.current = res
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
                {"label": "Secret Gist（私有，仅自己可访问）", "detail": "默认；不出现在个人主页或搜索中"},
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
        if not has_token:
            text = "Gists —"
            badge: Any = None
            tooltip = "WincGists：尚未登录"
        elif self.error:
            text = "Gists !"
            badge = True
            tooltip = "WincGists：" + self.error[:160]
        elif self.loading:
            text = "Gists …"
            badge = True
            tooltip = "WincGists：正在加载"
        elif self.loaded:
            text = f"Gists {len(self.gists)}"
            badge = len(self.gists) or None
            tooltip = f"WincGists：{len(self.gists)} 个 Gist（点击快速打开）"
        else:
            text = "Gists"
            badge = None
            tooltip = "WincGists：点击快速打开"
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
                self.open_gist(self.current_id)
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

        for g in shown:
            gid = str(g.get("id") or "")
            files = g.get("files") or {}
            try:
                count = len(files)
            except TypeError:
                count = 0
            desc = str(g.get("description") or "(无描述)").strip() or "(无描述)"
            visibility = "公开" if g.get("public") else "私密"
            date = str(g.get("updated_at") or "")[:10]
            meta = f"{visibility} · {count} 个文件" + (f" · {date}" if date else "")
            children = [t(desc), t(meta, muted=True)]
            names = list(files.keys())[:3]
            if names:
                children.append(t("  ".join(names), muted=True))
            nodes.append(card(children, click_id="gist:" + gid))
        if len(self.gists) >= MAX_GISTS:
            nodes.append(t("仅加载了前 100 个 Gist（GitHub API 分页上限）。", muted=True))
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
        meta = ("公开" if g.get("public") else "私密") + f" · {len(self._file_items())} 个文件"
        if g.get("updated_at"):
            meta += " · 更新于 " + str(g.get("updated_at"))[:19].replace("T", " ")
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
        can_save = bool(self.last_opened and self.last_opened[0] == self.current_id)
        if can_save:
            nodes.append(btn(
                "detail:sync", "保存当前编辑器", primary=True,
                tooltip=f"把当前 Winc 编辑器全文写回：{self.last_opened[1]}",
            ))
        else:
            nodes.append(t("点击文件卡片在 Winc 中打开；编辑后回到这里保存。", muted=True))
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
                children.append(t("内容被 GitHub 截断", tone="warning"))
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
        self.rpc.notify("winc/render", {"page": PAGE_ID, "nodes": nodes})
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
            self.update_status()
            return True
        if method == "winc/settingsChanged":
            old = self.settings
            settings = params.get("settings")
            self.settings = settings if isinstance(settings, dict) else {}
            self._token = UNSET
            self._token_kind = None
            self._oauth_client = None
            if old != self.settings:
                with self._auth_lock:
                    flow = self._oauth_flow
                    if flow is not None:
                        flow["cancel"].set()
                        self._oauth_flow = None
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
            nid = params.get("id")
            if isinstance(nid, str):
                self.on_click(nid)
            return True
        if method == "winc/statusClicked":
            self.action_quick_open()
            return True
        if method == "winc/action":
            name = params.get("action")
            if isinstance(name, str):
                self.on_action(name)
            return True
        # winc/submit, winc/input, winc/change, winc/key and future host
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
