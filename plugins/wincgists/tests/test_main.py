"""Unit tests for the WincGists Winc code-plugin main process.

Run from the plugin directory with:

    python -m unittest discover -s tests -v

The tests exercise pure helpers, the JSON-RPC framing/dispatch, OAuth token
storage/refresh and a local fake OAuth server.  They never call github.com
and never need a real token.
"""

from __future__ import annotations

import base64
import http.server
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.parse
from pathlib import Path, PureWindowsPath
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
# Never pick up the developer's real DPAPI token file or environment token.
os.environ["WINC_GISTS_CONFIG_DIR"] = tempfile.mkdtemp(prefix="wincgists-tests-")
for _name in ("WINC_GISTS_TOKEN", "GISTPAD_TOKEN", "WINC_GISTS_API_BASE",
              "GISTPAD_API_BASE", "WINC_GISTS_OAUTH_BASE", "WINC_GISTS_CLIENT_ID"):
    os.environ.pop(_name, None)
SPEC = importlib.util.spec_from_file_location("wincgists_main", ROOT / "main.py")
assert SPEC and SPEC.loader
wg = importlib.util.module_from_spec(SPEC)
sys.modules["wincgists_main"] = wg
SPEC.loader.exec_module(wg)


def frame(message: dict) -> bytes:
    body = json.dumps(message, ensure_ascii=False).encode("utf-8")
    return f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body


class FakeStdin:
    def __init__(self, data: bytes) -> None:
        self.buffer = io.BytesIO(data)


class FakeStdout:
    def __init__(self) -> None:
        self.buffer = io.BytesIO()


class NodeHelperTests(unittest.TestCase):
    def test_text_variants(self) -> None:
        self.assertEqual(wg.t("hello", muted=True)["type"], "text")
        self.assertTrue(wg.t("x", mono=True)["mono"])
        self.assertEqual(wg.t("oops", tone="error")["tone"], "error")

    def test_heading_and_separator(self) -> None:
        self.assertEqual(wg.h("WincGists"), {"type": "heading", "text": "WincGists"})
        self.assertEqual(wg.sep(), {"type": "separator"})

    def test_button_fields(self) -> None:
        n = wg.btn("nav:refresh", "刷新", primary=True, disabled=True,
                        tooltip="tip", compact=True)
        self.assertEqual(n["type"], "button")
        self.assertEqual(n["id"], "nav:refresh")
        self.assertTrue(n["primary"] and n["disabled"] and n["compact"])
        self.assertEqual(n["tooltip"], "tip")

    def test_row_and_card(self) -> None:
        children = [wg.t("a")]
        self.assertEqual(wg.row(children)["direction"], "row")
        card = wg.card(children, click_id="gist:abc")
        self.assertEqual(card["style"], "card")
        self.assertEqual(card["direction"], "column")
        self.assertTrue(card["click"])
        self.assertEqual(card["id"], "gist:abc")
        self.assertNotIn("id", wg.card(children))

    def test_link_and_code(self) -> None:
        self.assertEqual(wg.link("GitHub", "https://github.com")["url"],
                         "https://github.com")
        block = wg.code_block("a = 1", "python")
        self.assertEqual(block["type"], "code")
        self.assertEqual(block["language"], "python")


class SelectionTests(unittest.TestCase):
    def test_selected_text_handles_single_and_multiple_selections(self) -> None:
        editor = {
            "text": "alpha\nbeta\ngamma",
            "selections": [
                {"start": {"line": 2, "column": 1}, "end": {"line": 2, "column": 3}},
                {"start": {"line": 1, "column": 1}, "end": {"line": 1, "column": 6}},
            ],
        }
        self.assertEqual(wg.selected_text(editor), "be\nalpha")

    def test_selected_text_clamps_and_ignores_carets(self) -> None:
        editor = {
            "text": "one\ntwo",
            "selections": [
                {"start": {"line": 2, "column": 2}, "end": {"line": 2, "column": 2}},
                {"start": {"line": 1, "column": 1}, "end": {"line": 9, "column": 1}},
            ],
        }
        self.assertEqual(wg.selected_text(editor), "")

    def test_selected_text_without_full_text_returns_empty(self) -> None:
        self.assertEqual(wg.selected_text({"selections": []}), "")


class CacheNameTests(unittest.TestCase):
    def test_normal_name_survives(self) -> None:
        self.assertEqual(wg.safe_cache_name("notes.md"), "notes.md")

    def test_windows_forbidden_characters_replaced(self) -> None:
        out = wg.safe_cache_name('a<b>c:"d/e\\f|g?h*')
        self.assertEqual(out, "a_b_c__d_e_f_g_h_")

    def test_trailing_dots_and_spaces_stripped(self) -> None:
        self.assertEqual(wg.safe_cache_name("name. "), "name")

    def test_empty_fallback(self) -> None:
        self.assertEqual(wg.safe_cache_name(""), "untitled.txt")

    def test_long_name_gets_hash_suffix(self) -> None:
        long = "a" * 200 + ".txt"
        out = wg.safe_cache_name(long)
        self.assertLess(len(out), 120)
        self.assertEqual(out, wg.safe_cache_name(long))
        self.assertNotEqual(out, wg.safe_cache_name("b" * 200 + ".txt"))

    def test_decode_gist_file(self) -> None:
        raw = b"\x00\x01binary"
        gist_file = {"content": base64.b64encode(raw).decode("ascii"), "encoding": "base64"}
        self.assertEqual(wg._decode_gist_file(gist_file), raw)
        self.assertEqual(wg._decode_gist_file({"content": "text"}), b"text")
        self.assertEqual(wg._decode_gist_file({}), b"")

    def test_first_line(self) -> None:
        self.assertEqual(wg._first_line("\n\n  hello world  \nnext"), "hello world")


class RpcFramingTests(unittest.TestCase):
    def test_read_message_roundtrip(self) -> None:
        original_stdin = sys.stdin
        try:
            sys.stdin = FakeStdin(frame({"jsonrpc": "2.0", "method": "winc/initialize", "params": {}}))
            msg = wg.WincRpc().read_message()
            self.assertEqual(msg["method"], "winc/initialize")
        finally:
            sys.stdin = original_stdin

    def test_read_message_eof(self) -> None:
        original_stdin = sys.stdin
        try:
            sys.stdin = FakeStdin(b"")
            self.assertIsNone(wg.WincRpc().read_message())
        finally:
            sys.stdin = original_stdin

    def test_send_message_has_content_length(self) -> None:
        original_stdout = sys.stdout
        fake = FakeStdout()
        try:
            sys.stdout = fake
            wg.WincRpc().notify("winc/render", {"page": "wincgists", "nodes": []})
            data = fake.buffer.getvalue()
            head, body = data.split(b"\r\n\r\n", 1)
            self.assertEqual(head, f"Content-Length: {len(body)}".encode("ascii"))
            self.assertEqual(json.loads(body)["method"], "winc/render")
        finally:
            sys.stdout = original_stdout

    def test_request_returns_matching_result_and_queues_notifications(self) -> None:
        rpc = wg.WincRpc()
        incoming = [
            {"jsonrpc": "2.0", "method": "winc/settingsChanged", "params": {}},
            {"jsonrpc": "2.0", "id": 1, "result": {"value": "secret"}},
        ]
        sent: list[dict] = []
        rpc.read_message = lambda: incoming.pop(0) if incoming else None  # type: ignore[method-assign]
        rpc.send_message = sent.append  # type: ignore[method-assign]
        result = rpc.request("winc/getSecret", {"key": "githubToken"})
        self.assertEqual(result, {"value": "secret"})
        self.assertEqual(sent[0]["method"], "winc/getSecret")
        self.assertIsNotNone(rpc.pop_pending())

    def test_request_raises_on_winc_error(self) -> None:
        rpc = wg.WincRpc()
        incoming = [{"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "bad"}}]
        rpc.read_message = lambda: incoming.pop(0)  # type: ignore[method-assign]
        rpc.send_message = lambda msg: None  # type: ignore[method-assign]
        with self.assertRaises(wg.RpcError) as ctx:
            rpc.request("winc/getSecret", {"key": "x"})
        self.assertEqual(ctx.exception.code, -32602)


class FakeRpc:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict]] = []

    def notify(self, method: str, params: dict) -> None:
        self.sent.append((method, params))

    def request(self, method: str, params: dict):
        raise AssertionError(f"unexpected request in test: {method}")


class RenderTests(unittest.TestCase):
    def make_app(self):
        app = wg.WincGistsApp()
        app.rpc = FakeRpc()
        app.get_token = lambda **_: ""  # type: ignore[method-assign]
        return app

    def test_render_does_nothing_without_tabs(self) -> None:
        app = self.make_app()
        app.render()
        self.assertEqual(app.rpc.sent, [])

    def test_no_token_list_guides_setup(self) -> None:
        app = self.make_app()
        app.tabs.add(1)
        app.render()
        self.assertEqual(app.rpc.sent[0][0], "winc/render")
        payload = app.rpc.sent[0][1]
        self.assertEqual(payload["page"], "wincgists")
        text = json.dumps(payload["nodes"], ensure_ascii=False)
        self.assertIn("GitHub Token", text)

    def test_device_flow_shows_quick_copy_button_next_to_code(self) -> None:
        app = self.make_app()
        app._oauth_flow = {
            "user_code": "ABCD-1234", "verification_uri": "https://github.com/login/device",
            "deadline": time.time() + 600, "cancel": threading.Event(),
        }
        nodes = app.build_nodes()
        copy_buttons = []

        def walk(items):
            for item in items:
                yield item
                yield from walk(item.get("children") or [])

        for node in walk(nodes):
            if node.get("type") == "button" and node.get("id") == "nav:copy_oauth_code":
                copy_buttons.append(node)
        self.assertEqual(len(copy_buttons), 1)
        self.assertEqual(copy_buttons[0]["text"], "复制授权码")
        self.assertIn("ABCD-1234", json.dumps(nodes, ensure_ascii=False))

    def test_search_filters_loaded_gists(self) -> None:
        app = self.make_app()
        app.get_token = lambda **_: "x"  # type: ignore[method-assign]
        app.loaded = True
        app.gists = [
            {"id": "1", "description": "notes", "files": {"a.md": {}}, "public": False},
            {"id": "2", "description": "other", "files": {"b.txt": {}}, "public": True},
        ]
        app.query = "a.md"
        nodes = app.build_nodes()
        compact = json.dumps(nodes, ensure_ascii=False)
        self.assertIn("notes", compact)
        self.assertNotIn('"other"', compact)

    def test_detail_ui_is_quiet_by_default_and_file_cards_are_clickable(self) -> None:
        app = self.make_app()
        app.current_id = "abc"
        app.current = {
            "id": "abc", "description": "Notes", "public": False,
            "updated_at": "2026-12-25T01:00:00Z", "html_url": "https://gist.github.com/abc",
            "files": {"a.txt": {"size": 5, "language": "Text", "content": "hello"}},
        }
        nodes = app.build_detail_nodes()

        def walk(items):
            for item in items:
                yield item
                yield from walk(item.get("children") or [])

        all_nodes = list(walk(nodes))
        button_ids = [n["id"] for n in all_nodes if n.get("type") == "button"]
        self.assertEqual(button_ids, ["detail:back", "detail:refresh", "detail:more"])
        file_cards = [n for n in all_nodes if n.get("id") == "openfile:0"]
        self.assertEqual(len(file_cards), 1)
        self.assertTrue(file_cards[0].get("click"))
        compact = json.dumps(nodes, ensure_ascii=False)
        for hidden in ("删除此 Gist", "Fork 到我的账号", "添加当前编辑器为新文件", "删除 a.txt"):
            self.assertNotIn(hidden, compact)

        app.last_opened = ("abc", "a.txt")
        all_nodes = list(walk(app.build_detail_nodes()))
        sync = [n for n in all_nodes if n.get("id") == "detail:sync"]
        self.assertEqual(len(sync), 1)
        self.assertEqual(sync[0]["text"], "保存当前编辑器")
        self.assertTrue(sync[0].get("primary"))

    def test_more_actions_toggle_and_reset_when_leaving_detail(self) -> None:
        app = self.make_app()
        app.current_id = "abc"
        app.current = {"id": "abc", "description": "Notes", "files": {"a.txt": {"content": "hello"}}}
        app.handle("winc/click", {"id": "detail:more"})
        self.assertTrue(app.show_more)

        def walk(items):
            for item in items:
                yield item
                yield from walk(item.get("children") or [])

        button_ids = [n["id"] for n in walk(app.build_detail_nodes()) if n.get("type") == "button"]
        for expected in ("detail:addfile", "detail:fork", "detail:delete", "deletefile:0"):
            self.assertIn(expected, button_ids)

        app.handle("winc/click", {"id": "detail:back"})
        self.assertEqual(app.view, "list")
        self.assertFalse(app.show_more)

    def test_detail_file_cards_offer_copy_raw_link(self) -> None:
        app = self.make_app()
        app.current_id = "abc"
        app.current = {
            "id": "abc", "description": "Notes",
            "files": {
                "b.txt": {"raw_url": "https://gist.githubusercontent.com/u/abc/raw/b.txt"},
                "a.txt": {"raw_url": "https://gist.githubusercontent.com/u/abc/raw/a.txt"},
            },
        }
        nodes = app.build_detail_nodes()

        def walk(items):
            for item in items:
                yield item
                yield from walk(item.get("children") or [])

        all_nodes = list(walk(nodes))
        raw_buttons = [n for n in all_nodes if n.get("id") == "rawfile:0"]
        self.assertEqual(len(raw_buttons), 1)
        self.assertEqual(raw_buttons[0]["text"], "复制 RAW 链接")
        self.assertIn("a.txt", raw_buttons[0]["tooltip"])
        self.assertEqual(len([n for n in all_nodes if n.get("id") == "rawfile:1"]), 1)
        self.assertEqual(len([n for n in all_nodes if n.get("id") == "openfile:0"]), 1)

    def test_detail_hides_copy_raw_link_when_github_omits_it(self) -> None:
        app = self.make_app()
        app.current_id = "abc"
        app.current = {"id": "abc", "files": {"a.txt": {"content": "hello"}}}
        compact = json.dumps(app.build_detail_nodes(), ensure_ascii=False)
        self.assertNotIn("rawfile:", compact)
        self.assertIn("openfile:0", compact)

    def test_copy_raw_link_uses_github_api_raw_url_of_selected_file(self) -> None:
        app = self.make_app()
        app.rpc = FakeRpc()
        app.tabs.add(1)
        app.current_id = "abc"
        app.current = {
            "id": "abc", "description": "Notes",
            "files": {
                "b.txt": {"raw_url": "https://gist.githubusercontent.com/u/abc/raw/b.txt"},
                "a.txt": {"raw_url": "https://gist.githubusercontent.com/u/abc/raw/a.txt"},
            },
        }
        with mock.patch.object(wg, "copy_text_to_clipboard", return_value=True) as copied:
            app.handle("winc/click", {"id": "rawfile:0"})
        copied.assert_called_once_with("https://gist.githubusercontent.com/u/abc/raw/a.txt")
        self.assertIn("已复制 a.txt 的 RAW 链接", app.notice or "")
        self.assertEqual(app.notice_tone, "success")
        renders = [p for m, p in app.rpc.sent if m == "winc/render"]
        rendered = json.dumps(renders[-1]["nodes"], ensure_ascii=False)
        self.assertIn("已复制 a.txt 的 RAW 链接", rendered)

    def test_copy_raw_link_handles_missing_url_or_clipboard_failure(self) -> None:
        app = self.make_app()
        app.rpc = FakeRpc()
        app.tabs.add(1)
        app.current_id = "abc"
        app.current = {"id": "abc", "files": {"a.txt": {"content": "hello"}}}
        with mock.patch.object(wg, "copy_text_to_clipboard") as copied:
            app.handle("winc/click", {"id": "rawfile:0"})
        copied.assert_not_called()
        self.assertIn("没有返回", app.notice or "")
        self.assertEqual(app.notice_tone, "error")

        app.current["files"]["a.txt"]["raw_url"] = "https://gist.githubusercontent.com/u/abc/raw/a.txt"
        with mock.patch.object(wg, "copy_text_to_clipboard", return_value=False):
            app.handle("winc/click", {"id": "rawfile:0"})
        self.assertIn("无法写入系统剪贴板", app.notice or "")
        self.assertEqual(app.notice_tone, "error")

        app.handle("winc/click", {"id": "rawfile:99"})
        self.assertIn("不存在", app.notice or "")
        self.assertEqual(app.notice_tone, "error")


class DispatchTests(unittest.TestCase):
    def test_initialize_stores_settings(self) -> None:
        app = wg.WincGistsApp()
        app.rpc = FakeRpc()
        self.assertTrue(app.handle("winc/initialize", {"settings": {"apiBase": "http://x"}}))
        self.assertEqual(app.settings["apiBase"], "http://x")

    def test_exit_stops(self) -> None:
        self.assertFalse(wg.WincGistsApp().handle("winc/exit", {}))

    def test_page_closed_removes_tab(self) -> None:
        app = wg.WincGistsApp()
        app.tabs.add(3)
        app.handle("winc/pageClosed", {"tab": 3})
        self.assertNotIn(3, app.tabs)

    def test_click_refresh_calls_reload(self) -> None:
        app = wg.WincGistsApp()
        called = []
        app.reload_gists = lambda: called.append(True)  # type: ignore[method-assign]
        app.handle("winc/click", {"id": "nav:refresh"})
        self.assertEqual(called, [True])

    def test_open_file_uses_notification_with_cache_path(self) -> None:
        app = wg.WincGistsApp()
        app.rpc = FakeRpc()
        app.current_id = "abc"
        app.current = {"id": "abc", "files": {"a.txt": {"content": "hello", "truncated": False}}}
        app.action_open_file(0)
        opens = [params for method, params in app.rpc.sent if method == "winc/openFile"]
        self.assertEqual(len(opens), 1)
        self.assertEqual(opens[0]["view"], "text")
        self.assertEqual(Path(opens[0]["path"]).read_bytes(), b"hello")
        self.assertIsNone(app.error)

    def test_open_file_preserves_unuploaded_local_cache_edits(self) -> None:
        app = wg.WincGistsApp()
        app.rpc = FakeRpc()
        gid = "preserve-local-cache-edits-test"
        app.current_id = gid
        app.current = {"id": gid, "files": {"a.txt": {"content": "remote text", "truncated": False}}}
        path = app.cache_path(gid, "a.txt")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"local draft")
        app.ask_pick = mock.Mock(return_value=1)  # type: ignore[method-assign]
        try:
            app.action_open_file(0)
            self.assertEqual(path.read_bytes(), b"local draft")
            self.assertIn("已保留本地内容", app.notice or "")
            app.ask_pick.assert_called_once()
            opens = [params for method, params in app.rpc.sent if method == "winc/openFile"]
            self.assertEqual(len(opens), 1)
            self.assertEqual(app.last_opened, (gid, "a.txt"))
        finally:
            path.unlink(missing_ok=True)
            try:
                path.parent.rmdir()
            except OSError:
                pass

    def test_new_from_selection_creates_gist_with_selected_text(self) -> None:
        app = wg.WincGistsApp()
        app.rpc = FakeRpc()
        app.get_editor = lambda: {  # type: ignore[method-assign]
            "path": r"C:\work\notes.md",
            "text": "alpha\nbeta\ngamma",
            "selections": [
                {"start": {"line": 2, "column": 1}, "end": {"line": 2, "column": 3}},
            ],
        }
        app.ask_input = mock.Mock(side_effect=["desc", "beta.txt"])  # type: ignore[method-assign]
        app.ask_pick = mock.Mock(return_value=0)  # type: ignore[method-assign]
        calls: list[tuple] = []

        def api(url, method="GET", payload=None):
            calls.append((url, method, payload))
            return {"id": "new-id", "files": {"beta.txt": {"content": "be"}}}

        app.api = api  # type: ignore[method-assign]
        app.reload_gists = lambda: None  # type: ignore[method-assign]
        app.action_new_from_selection()
        self.assertEqual(calls, [("/gists", "POST", {
            "description": "desc",
            "public": False,
            "files": {"beta.txt": {"content": "be"}},
        })])
        self.assertEqual(app.current_id, "new-id")
        self.assertEqual(app.notice, "Gist 已创建。")

    def test_quick_open_picks_and_opens_gist(self) -> None:
        app = wg.WincGistsApp()
        app.get_token = lambda **_: "x"  # type: ignore[method-assign]
        app.loaded = True
        app.gists = [{"id": "g1", "description": "one", "files": {"a.txt": {}}}]
        app.ask_pick = mock.Mock(return_value=0)  # type: ignore[method-assign]
        opened: list[str] = []
        app.open_gist = lambda gid: opened.append(gid)  # type: ignore[method-assign]
        app.action_quick_open()
        self.assertEqual(opened, ["g1"])

    def test_status_item_reports_gist_count(self) -> None:
        app = wg.WincGistsApp()
        app.rpc = FakeRpc()
        app._token = "x"
        app.loaded = True
        app.gists = [{"id": "1"}, {"id": "2"}, {"id": "3"}]
        app.update_status()
        status = [p for m, p in app.rpc.sent if m == "winc/setStatus"]
        badge = [p for m, p in app.rpc.sent if m == "winc/setBadge"]
        self.assertEqual(status[0]["text"], "Gists 3")
        self.assertEqual(status[0]["align"], "left")
        self.assertEqual(badge[0]["badge"], 3)

    def test_quick_open_clips_multiline_labels(self) -> None:
        app = wg.WincGistsApp()
        app.get_token = lambda **_: "x"  # type: ignore[method-assign]
        app.loaded = True
        app.gists = [{"id": "g1", "description": "line1\n" + "x" * 300,
                     "files": {"a.txt": {}}}]
        app.ask_pick = mock.Mock(return_value=None)  # type: ignore[method-assign]
        app.action_quick_open()
        items = app.ask_pick.call_args.args[1]
        self.assertNotIn("\n", items[0]["label"])
        self.assertLessEqual(len(items[0]["label"]), 200)

    def test_status_click_opens_quick_picker(self) -> None:
        app = wg.WincGistsApp()
        called: list[bool] = []
        app.action_quick_open = lambda: called.append(True)  # type: ignore[method-assign]
        self.assertTrue(app.handle("winc/statusClicked", {"id": "wincgists"}))
        self.assertEqual(called, [True])

    def test_unknown_method_ignored(self) -> None:
        self.assertTrue(wg.WincGistsApp().handle("winc/whatever", {}))


class BrowserOpenTests(unittest.TestCase):
    def run_windows(self, returncode=0, error=None):
        with mock.patch.object(wg.os, "name", "nt"), \
                mock.patch.object(wg.os.environ, "get", return_value=r"C:\Windows"), \
                mock.patch.object(wg.subprocess, "run", return_value=mock.Mock(returncode=returncode),
                                  side_effect=error) as run:
            opened = wg.open_authorization_page("https://github.com/login/device")
        return opened, run

    def test_windows_uses_brokered_winrt_launcher(self) -> None:
        opened, run = self.run_windows(returncode=0)
        self.assertTrue(opened)
        argv = run.call_args.args[0]
        self.assertEqual(
            argv[:5],
            [wg.os.path.join(r"C:\Windows", "System32", "WindowsPowerShell", "v1.0", "powershell.exe"),
             "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass"],
        )
        self.assertEqual(argv[5], "-EncodedCommand")
        script = base64.b64decode(argv[6]).decode("utf-16le")
        self.assertIn("Windows.System.Launcher", script)
        self.assertIn("LaunchUriAsync([Uri]$env:WINC_GISTS_OPEN_URL)", script)
        kwargs = run.call_args.kwargs
        self.assertEqual(kwargs["env"]["WINC_GISTS_OPEN_URL"], "https://github.com/login/device")
        self.assertEqual(kwargs["timeout"], 12)
        self.assertTrue(kwargs["close_fds"])
        self.assertEqual(kwargs["stdout"], wg.subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], wg.subprocess.DEVNULL)

    def test_winrt_script_never_interpolates_url_into_powershell(self) -> None:
        with mock.patch.object(wg.os, "name", "nt"), \
                mock.patch.object(wg.os.environ, "get", return_value=r"C:\Windows"), \
                mock.patch.object(wg.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            self.assertTrue(wg.open_authorization_page("https://example.test/a'b"))
        argv = run.call_args.args[0]
        script = base64.b64decode(argv[6]).decode("utf-16le")
        self.assertNotIn("example.test", script)
        self.assertEqual(run.call_args.kwargs["env"]["WINC_GISTS_OPEN_URL"], "https://example.test/a'b")

    def test_unsafe_authorization_url_is_rejected(self) -> None:
        for bad in ("http://github.com/login/device", "https://user:pw@github.com/x",
                    "https://github.com/x\ncalc", "javascript:alert(1)", ""):
            with mock.patch.object(wg.os, "name", "nt"), \
                    mock.patch.object(wg.subprocess, "run") as run:
                self.assertFalse(wg.open_authorization_page(bad), bad)
            run.assert_not_called()

    def test_non_windows_defers_to_winc_open_url(self) -> None:
        with mock.patch.object(wg.os, "name", "posix"), mock.patch.object(wg.subprocess, "run") as run:
            self.assertFalse(wg.open_authorization_page("https://github.com/login/device"))
        run.assert_not_called()

    def test_winrt_failure_or_nonzero_exit_falls_back(self) -> None:
        opened, _ = self.run_windows(returncode=6)
        self.assertFalse(opened)
        opened, _ = self.run_windows(error=OSError("blocked"))
        self.assertFalse(opened)
        opened, _ = self.run_windows(error=wg.subprocess.TimeoutExpired("powershell", 12))
        self.assertFalse(opened)


class SyncSafetyTests(unittest.TestCase):
    def make_app(self, editor: dict):
        app = wg.WincGistsApp()
        app.rpc = FakeRpc()
        app.tabs.add(1)
        app.get_token = lambda **_: "x"  # type: ignore[method-assign]
        app.get_editor = lambda: editor  # type: ignore[method-assign]
        app.current_id = "gid-a"
        app.current = {"id": "gid-a"}
        return app

    def test_unrelated_editor_is_never_uploaded(self) -> None:
        app = self.make_app({"path": str(ROOT / "main.py"), "text": "unrelated"})
        calls: list[tuple] = []
        app.api = lambda *a, **k: calls.append((a, k))  # type: ignore[method-assign]
        app.action_sync_current()
        self.assertEqual(calls, [])
        self.assertIn("不是从 WincGists 打开", app.error or "")

    def test_editor_without_path_is_not_uploaded(self) -> None:
        app = self.make_app({"text": "untitled draft"})
        app.api = lambda *a, **k: self.fail("must not call the API")  # type: ignore[method-assign]
        app.action_sync_current()
        self.assertIn("不是从 WincGists 打开", app.error or "")

    def test_opened_editor_uploads_to_matching_gist(self) -> None:
        path = str(wg.CACHE_ROOT / "gid-a" / "notes.md")
        app = self.make_app({"path": path, "text": "edited"})
        key = wg.normalize_path(path)
        app.opened[key] = ("gid-a", "notes.md")
        app.opened_bases[key] = wg.file_sha256(b"base")
        calls: list[tuple] = []

        def api(url: str, method: str = "GET", payload=None):
            calls.append((url, method, payload))
            if method == "GET":
                return {"id": "gid-a", "files": {"notes.md": {"content": "base", "truncated": False}}}
            return {"id": "gid-a"}

        app.api = api  # type: ignore[method-assign]
        app.action_sync_current()
        self.assertEqual(calls, [("/gists/gid-a", "GET", None),
                                  ("/gists/gid-a", "PATCH",
                                  {"files": {"notes.md": {"content": "edited"}}})])
        self.assertIn("已把当前编辑器内容保存回", app.notice or "")

    def test_editor_from_another_gist_is_blocked(self) -> None:
        path = str(wg.CACHE_ROOT / "gid-b" / "notes.md")
        app = self.make_app({"path": path, "text": "belongs to b"})
        app.opened[wg.normalize_path(path)] = ("gid-b", "notes.md")
        app.api = lambda *a, **k: self.fail("must not call the API")  # type: ignore[method-assign]
        app.action_sync_current()
        self.assertIn("另一个 Gist", app.error or "")


class SafetyTests(unittest.TestCase):
    def make_app(self) -> wg.WincGistsApp:
        app = wg.WincGistsApp()
        app.rpc = FakeRpc()
        app.rpc.request = mock.Mock(return_value={"value": None})  # type: ignore[method-assign]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        app.token_store = wg.TokenStore(Path(tmp.name) / "oauth.json")
        app.handle("winc/initialize", {"settings": {"apiBase": "https://api.github.com"}})
        return app

    def test_truncated_file_is_replaced_with_full_raw_content(self) -> None:
        app = self.make_app()
        gid = "truncated-open-test"
        app.current_id = gid
        app.current = {"id": gid, "files": {"big.txt": {
            "content": "PARTIAL", "truncated": True, "size": 12,
            "raw_url": "https://raw.example.test/big.txt",
        }}}
        with mock.patch.object(wg, "fetch_full_gist_file", return_value=b"FULL-CONTENT"):
            app.action_open_file(0)
        self.assertEqual(app.cache_path(gid, "big.txt").read_bytes(), b"FULL-CONTENT")
        self.assertNotIn(wg.normalize_path(str(app.cache_path(gid, "big.txt"))), app.readonly)
        self.assertIsNone(app.error)

    def test_truncated_file_without_full_content_opens_read_only(self) -> None:
        app = self.make_app()
        gid = "truncated-readonly-test"
        app.current_id = gid
        app.current = {"id": gid, "files": {"big.txt": {
            "content": "PARTIAL", "truncated": True, "size": 999,
            "raw_url": "https://raw.example.test/big.txt",
        }}}
        with mock.patch.object(wg, "fetch_full_gist_file", return_value=None):
            app.action_open_file(0)
        key = wg.normalize_path(str(app.cache_path(gid, "big.txt")))
        self.assertIn(key, app.readonly)
        self.assertIn("保存已禁用", app.notice or "")

    def test_fetch_full_gist_file_checks_https_and_size(self) -> None:
        gist_file = {"raw_url": "http://raw.example.test/a", "size": 3}
        self.assertIsNone(wg.fetch_full_gist_file(gist_file))

        gist_file = {"raw_url": "https://raw.example.test/a", "size": 3}
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = b"abc"
        with mock.patch.object(wg.urllib.request, "urlopen", return_value=response):
            self.assertEqual(wg.fetch_full_gist_file(gist_file), b"abc")

    def test_oauth_token_bound_to_other_api_base_is_refused(self) -> None:
        app = self.make_app()
        app.settings["apiBase"] = "https://evil.example"
        app._oauth_record = wg._oauth_token_record(
            {"access_token": "gho_secret", "scope": "gist"}, api_base="https://api.github.com")
        app._oauth_loaded = True
        self.assertIsNone(app.get_token())
        self.assertIn("属于 https://api.github.com", app.auth_error or "")

    def test_pat_is_refused_after_api_base_changes_host(self) -> None:
        app = self.make_app()
        with mock.patch.dict(wg.os.environ, {"WINC_GISTS_TOKEN": "pat-secret"}):
            self.assertEqual(app.get_token(), "pat-secret")
            app.settings["apiBase"] = "https://evil.example"
            app.get_token(reset=True)
        self.assertIsNone(app._token)
        self.assertIn("只允许用于 api.github.com", app.auth_error or "")

    def test_add_editor_file_asks_before_overwriting_same_name(self) -> None:
        app = self.make_app()
        app.current = {"id": "gid-add", "files": {"notes.md": {"content": "old"}}}
        app.current_id = "gid-add"
        app.get_editor = lambda: {"text": "new", "path": "C:\\tmp\\notes.md"}  # type: ignore[method-assign]
        app.ask_input = mock.Mock(return_value="notes.md")  # type: ignore[method-assign]
        app.ask_pick = mock.Mock(return_value=0)  # type: ignore[method-assign]
        app.api = mock.Mock()  # type: ignore[method-assign]
        app.action_add_editor_file()
        app.ask_pick.assert_called_once()
        app.api.assert_not_called()

    def test_saving_preserved_local_edits_does_not_report_false_remote_change(self) -> None:
        app = self.make_app()
        gid = "local-edits-save-test"
        app.current_id = gid
        app.current = {"id": gid, "files": {"notes.md": {"content": "base", "truncated": False}}}
        path = app.cache_path(gid, "notes.md")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"local edit")
        app.record_cache_base(gid, "notes.md", b"base")
        app.action_open_file(0)
        self.assertEqual(app.opened_bases[wg.normalize_path(str(path))], wg.file_sha256(b"base"))

        app.get_editor = lambda: {"path": str(path), "text": "local edit"}  # type: ignore[method-assign]
        app.ask_pick = mock.Mock(return_value=0)  # type: ignore[method-assign]
        calls: list[tuple] = []

        def api(url: str, method: str = "GET", payload=None):
            calls.append((url, method, payload))
            if method == "GET":
                return {"id": gid, "files": {"notes.md": {"content": "base", "truncated": False}}}
            return {"id": gid}

        app.api = api  # type: ignore[method-assign]
        app.action_sync_current()
        app.ask_pick.assert_not_called()
        self.assertIn(("/gists/" + gid, "PATCH",
                       {"files": {"notes.md": {"content": "local edit"}}}), calls)
        self.assertIn("已把当前编辑器内容保存回", app.notice or "")


class ManifestTests(unittest.TestCase):
    def test_manifest_is_valid_json_and_code_plugin(self) -> None:
        manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["type"], "code")
        self.assertEqual(manifest["id"], "qianfanguojin.wincgists")
        self.assertEqual(manifest["name"], "WincGists")
        self.assertIn("main", manifest)
        self.assertIn("pages", manifest["contributes"])
        permissions = manifest["permissions"]
        self.assertIn({"kind": "file", "scope": "all"}, permissions)
        self.assertIn({"kind": "process", "command": "python"}, permissions)
        self.assertIn({"kind": "process", "command": "python3"}, permissions)
        self.assertIn("windows", manifest["main"]["command"])
        self.assertIn("main.py", manifest["main"]["command"]["windows"])
        self.assertIn("python", manifest["main"]["command"]["default"])
        self.assertIn("main.py", manifest["main"]["command"]["default"])

    def test_every_page_id_has_matching_reference(self) -> None:
        manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
        pages = {p["id"]: p for p in manifest["contributes"]["pages"]}
        self.assertEqual(pages["wincgists"]["where"], "sidebar")
        for button in manifest["contributes"].get("buttons", []):
            target = button["command"]
            self.assertTrue(target.startswith("page:qianfanguojin.wincgists."))
            self.assertIn(target.rsplit(".", 1)[1], pages)

    def test_new_feature_menus_and_keybindings_use_plugin_commands(self) -> None:
        manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
        menus = manifest["contributes"]["menus"]
        commands = {m["command"] for m in menus}
        for command in commands:
            self.assertTrue(command.startswith("main:qianfanguojin.wincgists."))
        self.assertIn("main:qianfanguojin.wincgists.quickopen", commands)
        self.assertIn("main:qianfanguojin.wincgists.newfromselection", commands)
        self.assertTrue(all(isinstance(m["where"], list) for m in menus))
        self.assertIn("tab", next(m["where"] for m in menus
                                if m["command"] == "main:qianfanguojin.wincgists.quickopen"))
        keys = {k["key"]: k["command"] for k in manifest["contributes"]["keybindings"]}
        self.assertEqual(keys["ctrl+alt+o"], "main:qianfanguojin.wincgists.quickopen")
        self.assertEqual(keys["ctrl+alt+shift+n"], "main:qianfanguojin.wincgists.newfromselection")


# ---------------------------------------------------------------------------
# OAuth Device Flow, encrypted token storage and refresh
# ---------------------------------------------------------------------------


class _FakeOAuthHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:  # keep test output quiet
        pass

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length).decode("utf-8")
        form = {k: v[-1] for k, v in urllib.parse.parse_qs(raw, keep_blank_values=True).items()}
        self.server.requests.append({  # type: ignore[attr-defined]
            "path": self.path,
            "form": form,
            "accept": self.headers.get("Accept"),
            "content_type": self.headers.get("Content-Type"),
            "user_agent": self.headers.get("User-Agent"),
        })
        status, payload = self.server.responses.pop(0)  # type: ignore[attr-defined]
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _FakeHttpResponse:
    def __init__(self, payload) -> None:
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args) -> bool:
        return False

    def read(self) -> bytes:
        if isinstance(self.payload, bytes):
            return self.payload
        return json.dumps(self.payload).encode("utf-8")


class OAuthTokenStoreTests(unittest.TestCase):
    def test_record_normalisation_and_absolute_expiry(self) -> None:
        record = wg._oauth_token_record({
            "access_token": "gho_access",
            "token_type": "bearer",
            "scope": "gist offline_access",
            "refresh_token": "ghr_refresh",
            "expires_in": 28800,
            "refresh_token_expires_in": 15897600,
        }, now=1000)
        self.assertEqual(record["obtained_at"], 1000)
        self.assertEqual(record["expires_at"], 1000 + 28800)
        self.assertEqual(record["refresh_expires_at"], 1000 + 15897600)
        # poll_access_token() returns a record; the app normalises it again.
        again = wg._oauth_token_record(record, now=2000)
        self.assertEqual(again["expires_at"], record["expires_at"])
        self.assertEqual(again["refresh_expires_at"], record["refresh_expires_at"])
        self.assertEqual(again["refresh_token"], "ghr_refresh")

    def test_record_refresh_preserves_identity_and_old_refresh(self) -> None:
        old = {"access_token": "a1", "refresh_token": "r1", "login": "alice",
               "client_id": "cid", "token_type": "bearer", "scope": "gist",
               "refresh_expires_at": 9999999999}
        record = wg._oauth_token_record({"access_token": "a2", "expires_in": 60},
                                             now=100, previous=old)
        self.assertEqual(record["access_token"], "a2")
        self.assertEqual(record["refresh_token"], "r1")
        self.assertEqual(record["login"], "alice")
        self.assertEqual(record["client_id"], "cid")
        self.assertEqual(record["expires_at"], 160)
        self.assertEqual(record["refresh_expires_at"], 9999999999)

    def test_record_requires_access_token(self) -> None:
        with self.assertRaises(wg.OAuthError):
            wg._oauth_token_record({"token_type": "bearer"})

    def test_dpapi_store_roundtrip_and_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = wg.TokenStore(Path(tmp) / "oauth.json")
            record = {"access_token": "gho_super_secret_access", "refresh_token": "ghr_super_secret_refresh",
                      "expires_at": 123456, "login": "alice"}
            store.save(record)
            self.assertEqual(store.load(), record)
            raw = store.path.read_text(encoding="utf-8")
            envelope = json.loads(raw)
            self.assertEqual(envelope["version"], 1)
            if os.name == "nt":
                self.assertEqual(envelope["protection"], "dpapi")
                self.assertNotIn("gho_super_secret_access", raw)
                self.assertNotIn("ghr_super_secret_refresh", raw)
                self.assertFalse((store.path.parent / (store.path.name + ".tmp")).exists())
            else:
                self.assertEqual(envelope["protection"], "plain")
                self.assertEqual(store.path.stat().st_mode & 0o777, 0o600)
            store.clear()
            self.assertFalse(store.path.exists())
            self.assertIsNone(store.load())

    def test_corrupt_store_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = wg.TokenStore(Path(tmp) / "oauth.json")
            store.path.write_text("{not json", encoding="utf-8")
            with self.assertRaises(wg.TokenStoreError):
                store.load()

    def test_windows_default_storage_uses_low_integrity_appdata(self) -> None:
        # Winc launches code plugins at Low integrity; LocalAppData is not
        # writable from that token, LocalLow is.
        env = {
            "WINC_GISTS_CONFIG_DIR": "",
            "USERPROFILE": r"C:\Users\demo",
        }
        # Patch the Path factory as well: on Python 3.12/Linux, pathlib picks
        # WindowsPath whenever os.name is mocked to "nt" and then refuses to
        # instantiate it.  PureWindowsPath exercises the same Windows layout
        # without touching the host filesystem.
        expected = PureWindowsPath(r"C:\Users\demo") / "AppData" / "LocalLow" / "WincGists"
        with mock.patch.object(wg.os, "name", "nt"), \
                mock.patch.object(wg, "Path", PureWindowsPath), \
                mock.patch.dict(wg.os.environ, env, clear=False):
            self.assertEqual(wg.default_token_path(), expected / "oauth.json")
            self.assertEqual(wg.default_cache_root(), expected / "cache")

    def test_test_override_keeps_state_inside_override_directory(self) -> None:
        override = Path(os.environ["WINC_GISTS_CONFIG_DIR"])
        self.assertEqual(wg.default_token_path(), override / "oauth.json")
        self.assertEqual(wg.CACHE_ROOT, override / "cache")


class GitHubOAuthClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self.responses = [
            (200, {"device_code": "dev-123", "user_code": "ABCD-1234",
                   "verification_uri": "https://github.com/login/device",
                   "expires_in": 900, "interval": 5}),
            (200, {"error": "authorization_pending"}),
            (200, {"error": "slow_down", "interval": 10}),
            (200, {"access_token": "gho_1", "token_type": "bearer", "scope": "gist offline_access",
                   "refresh_token": "ghr_1", "expires_in": 28800,
                   "refresh_token_expires_in": 15897600}),
            (200, {"access_token": "gho_2", "token_type": "bearer", "scope": "gist offline_access",
                   "refresh_token": "ghr_2", "expires_in": 28800,
                   "refresh_token_expires_in": 15897600}),
        ]
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeOAuthHandler)
        self.server.daemon_threads = True
        self.server.responses = list(self.responses)  # type: ignore[attr-defined]
        self.server.requests = []  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.client = wg.GitHubOAuth("cid-test", self.base + "/", "http://api.example")

    def _stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def test_device_flow_pending_slow_down_success_and_refresh(self) -> None:
        device = self.client.request_device_code()
        self.assertEqual(device, {
            "device_code": "dev-123", "user_code": "ABCD-1234",
            "verification_uri": "https://github.com/login/device",
            "expires_in": 900, "interval": 5.0,
        })
        with self.assertRaises(wg.OAuthError) as pending:
            self.client.poll_access_token("dev-123")
        self.assertEqual(pending.exception.code, "authorization_pending")
        self.assertFalse(pending.exception.transient)
        with self.assertRaises(wg.OAuthError) as slow:
            self.client.poll_access_token("dev-123")
        self.assertEqual(slow.exception.code, "slow_down")
        self.assertEqual(slow.exception.interval, 10.0)

        before = int(time.time())
        record = self.client.poll_access_token("dev-123")
        self.assertEqual(record["access_token"], "gho_1")
        self.assertEqual(record["refresh_token"], "ghr_1")
        self.assertGreaterEqual(record["expires_at"], before + 28800)
        self.assertGreaterEqual(record["refresh_expires_at"], before + 15897600)

        record["login"] = "alice"
        record["client_id"] = "cid-test"
        refreshed = self.client.refresh("ghr_1", previous=record)
        self.assertEqual(refreshed["access_token"], "gho_2")
        self.assertEqual(refreshed["refresh_token"], "ghr_2")
        self.assertEqual(refreshed["login"], "alice")
        self.assertEqual(refreshed["client_id"], "cid-test")
        self.assertGreaterEqual(refreshed["expires_at"], before + 28800)

        requests = self.server.requests  # type: ignore[attr-defined]
        self.assertEqual([r["path"] for r in requests], [
            "/login/device/code",
            "/login/oauth/access_token",
            "/login/oauth/access_token",
            "/login/oauth/access_token",
            "/login/oauth/access_token",
        ])
        self.assertEqual(requests[0]["form"], {"client_id": "cid-test",
                                               "scope": "gist offline_access"})
        self.assertEqual(requests[0]["accept"], "application/json")
        self.assertEqual(requests[0]["content_type"], "application/x-www-form-urlencoded")
        self.assertEqual(requests[0]["user_agent"], f"WincGists/{wg.PLUGIN_VERSION}")
        self.assertEqual(requests[1]["form"]["grant_type"], wg.DEVICE_GRANT_TYPE)
        self.assertEqual(requests[1]["form"]["device_code"], "dev-123")
        self.assertEqual(requests[3]["form"]["device_code"], "dev-123")
        self.assertEqual(requests[4]["form"], {
            "client_id": "cid-test", "grant_type": "refresh_token", "refresh_token": "ghr_1",
        })
        self.assertNotIn("client_secret", json.dumps([r["form"] for r in requests]))

    def test_http_server_error_is_transient(self) -> None:
        self.server.responses[:] = [(500, {"error": "server_error", "error_description": "boom"})]  # type: ignore[attr-defined]
        with self.assertRaises(wg.OAuthError) as ctx:
            self.client.request_device_code()
        self.assertEqual(ctx.exception.code, "server_error")
        self.assertTrue(ctx.exception.transient)

    def test_oauth_error_messages_are_actionable(self) -> None:
        self.assertIn("Device Flow", wg.oauth_error_message("device_flow_disabled"))
        self.assertIn("拒绝", wg.oauth_error_message("access_denied"))
        self.assertIn("过期", wg.oauth_error_message("expired_token"))
        self.assertIn("unknown_code", wg.oauth_error_message("unknown_code"))


class FakeOAuthClient:
    def __init__(self, poll_sequence=None, *, login: str = "alice",
                 refresh_result=None, refresh_error=None) -> None:
        self.client_id = "cid-test"
        self.api_base = "https://api.github.com"
        self.device = {
            "device_code": "dev-123", "user_code": "ABCD-1234",
            "verification_uri": "https://github.com/login/device",
            "expires_in": 30, "interval": 0.01,
        }
        self.poll_sequence = poll_sequence
        self.login = login
        self.login_tokens: list[str] = []
        self.poll_calls: list[str] = []
        self.scopes: list[str] = []
        self.refresh_calls: list[tuple] = []
        self.refresh_result = refresh_result
        self.refresh_error = refresh_error

    def request_device_code(self, scope: str = wg.OAUTH_SCOPE) -> dict:
        self.scopes.append(scope)
        return dict(self.device)

    def poll_access_token(self, device_code: str) -> dict:
        self.poll_calls.append(device_code)
        if self.poll_sequence is None:
            raise wg.OAuthError("authorization_pending")
        item = self.poll_sequence.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def refresh(self, refresh_token: str, previous=None) -> dict:
        self.refresh_calls.append((refresh_token, dict(previous or {})))
        if self.refresh_error is not None:
            raise self.refresh_error
        return self.refresh_result

    def fetch_login(self, access_token: str) -> str:
        self.login_tokens.append(access_token)
        return self.login


class OAuthFakeRpc(FakeRpc):
    def request(self, method: str, params: dict):
        if method == "winc/getSecret":
            return {"value": None}
        raise AssertionError(f"unexpected request in test: {method}")


class AppOAuthTests(unittest.TestCase):
    def setUp(self) -> None:
        # Never launch a real browser from OAuth state-machine tests; the
        # broker path itself is covered in BrowserOpenTests.
        patcher = mock.patch.object(wg, "open_authorization_page", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_app(self, client: FakeOAuthClient):
        app = wg.WincGistsApp()
        app.rpc = OAuthFakeRpc()
        app.tabs.add(1)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        app.token_store = wg.TokenStore(Path(tmp.name) / "oauth.json")
        app.handle("winc/initialize", {"settings": {"apiBase": "https://api.github.com"}})
        app._oauth_client = client
        self.reloads: list[bool] = []
        app.reload_gists = lambda: self.reloads.append(True)  # type: ignore[method-assign]
        return app

    def wait_until(self, predicate, timeout: float = 3.0) -> None:
        deadline = time.time() + timeout
        while not predicate() and time.time() < deadline:
            time.sleep(0.005)
        self.assertTrue(predicate(), "timed out waiting for OAuth worker")

    def oauth_record(self, access: str = "gho_access", refresh: str = "ghr_refresh") -> dict:
        record = wg._oauth_token_record({
            "access_token": access, "token_type": "bearer", "scope": "gist offline_access",
            "refresh_token": refresh, "expires_in": 28800, "refresh_token_expires_in": 15897600,
        }, api_base="https://api.github.com")
        record["login"] = "alice"
        return record

    def test_login_shows_code_opens_browser_and_persists_tokens(self) -> None:
        fake = FakeOAuthClient([
            wg.OAuthError("authorization_pending"),
            wg.OAuthError("slow_down", interval=0.01),
            self.oauth_record(),
        ])
        app = self.make_app(fake)
        app.action_oauth_login()
        self.wait_until(lambda: app._oauth_flow is None)
        self.wait_until(lambda: self.reloads == [True])

        self.assertEqual(fake.scopes, ["gist offline_access"])
        self.assertEqual(fake.poll_calls, ["dev-123", "dev-123", "dev-123"])
        self.assertEqual(fake.login_tokens, ["gho_access"])
        methods = [m for m, _ in app.rpc.sent]
        self.assertIn("winc/render", methods)
        self.assertIn("winc/openUrl", methods)
        render_index = methods.index("winc/render")
        open_index = methods.index("winc/openUrl")
        self.assertLess(render_index, open_index)
        self.assertEqual(app.rpc.sent[open_index][1], {"url": "https://github.com/login/device"})
        first_nodes = json.dumps(app.rpc.sent[render_index][1]["nodes"], ensure_ascii=False)
        self.assertIn("ABCD-1234", first_nodes)
        self.assertIn("通过 GitHub 登录", first_nodes)
        self.assertIn("nav:oauth_cancel", first_nodes)

        stored = app.token_store.load()
        self.assertIsNotNone(stored)
        self.assertEqual(stored["access_token"], "gho_access")
        self.assertEqual(stored["refresh_token"], "ghr_refresh")
        self.assertEqual(stored["login"], "alice")
        self.assertEqual(stored["client_id"], "cid-test")
        self.assertIn("expires_at", stored)
        self.assertIn("refresh_expires_at", stored)
        self.assertEqual(app._token_kind, "oauth")
        self.assertEqual(app._token, "gho_access")
        self.assertEqual(app._token_kind, "oauth")
        self.assertIsNone(app.auth_error)
        self.assertIn("成功", app.notice or "")

        app.loaded = True
        app.gists = []
        rendered = json.dumps(app.build_nodes(), ensure_ascii=False)
        self.assertIn("已登录 GitHub：alice", rendered)
        self.assertIn("nav:oauth_logout", rendered)
        self.assertNotIn("nav:oauth_login", rendered)

    def test_denied_authorization_reports_error_without_storing_token(self) -> None:
        fake = FakeOAuthClient([wg.OAuthError("access_denied", "user said no")])
        app = self.make_app(fake)
        app.action_oauth_login()
        self.wait_until(lambda: app._oauth_flow is None)
        self.assertIn("拒绝", app.auth_error or "")
        self.assertIsNone(app.token_store.load())

    def test_login_uses_winrt_broker_without_winc_open_url(self) -> None:
        fake = FakeOAuthClient([wg.OAuthError("access_denied", "user said no")])
        app = self.make_app(fake)
        with mock.patch.object(wg, "open_authorization_page", return_value=True) as opened:
            app.action_oauth_login()
            self.wait_until(lambda: app._oauth_flow is None)
        opened.assert_called_once_with("https://github.com/login/device")
        methods = [method for method, _ in app.rpc.sent]
        self.assertIn("winc/render", methods)
        self.assertIn("winc/setStatus", methods)
        self.assertNotIn("winc/openUrl", methods)
        self.assertEqual(self.reloads, [])
        self.assertIsNone(app._token_kind)

    def test_copy_oauth_code_puts_current_code_on_clipboard(self) -> None:
        fake = FakeOAuthClient(None)
        app = self.make_app(fake)
        app.action_oauth_login()
        try:
            with mock.patch.object(wg, "copy_text_to_clipboard", return_value=True) as copied:
                app.handle("winc/click", {"id": "nav:copy_oauth_code"})
            copied.assert_called_once_with("ABCD-1234")
            self.assertIn("已复制", app.notice or "")
            self.assertEqual(app.notice_tone, "success")
            render_events = [params for method, params in app.rpc.sent if method == "winc/render"]
            rendered = json.dumps(render_events[-1]["nodes"], ensure_ascii=False)
            self.assertIn("授权码已复制", rendered)
            self.assertIn("nav:copy_oauth_code", rendered)
        finally:
            app.action_oauth_cancel()
            app._oauth_flow = None

    def test_copy_oauth_code_failure_asks_user_to_copy_manually(self) -> None:
        fake = FakeOAuthClient(None)
        app = self.make_app(fake)
        app.action_oauth_login()
        try:
            with mock.patch.object(wg, "copy_text_to_clipboard", return_value=False):
                app.handle("winc/click", {"id": "nav:copy_oauth_code"})
            self.assertIn("手动", app.notice or "")
            self.assertEqual(app.notice_tone, "error")
        finally:
            app.action_oauth_cancel()
            app._oauth_flow = None

    def test_copy_oauth_code_without_active_flow_reports_nothing_to_copy(self) -> None:
        app = self.make_app(FakeOAuthClient(None))
        with mock.patch.object(wg, "copy_text_to_clipboard") as copied:
            app.handle("winc/click", {"id": "nav:copy_oauth_code"})
        copied.assert_not_called()
        self.assertIn("没有可复制", app.notice or "")
        self.assertEqual(app.notice_tone, "error")

    def test_persistence_failure_keeps_session_token_and_reports_warning(self) -> None:
        fake = FakeOAuthClient([self.oauth_record()])
        app = self.make_app(fake)
        with mock.patch.object(app.token_store, "save",
                               side_effect=wg.TokenStoreError("无法保存登录凭据：denied")):
            app.action_oauth_login()
            self.wait_until(lambda: app._oauth_flow is None)
            self.wait_until(lambda: self.reloads == [True])
        self.assertEqual(app._token_kind, "oauth")
        self.assertEqual(app._token, "gho_access")
        self.assertIn("denied", app.auth_error or "")
        self.assertIn("授权成功", app.notice or "")
        self.assertIn("未能保存", app.notice or "")
        self.assertIsNone(app.token_store.load())
        app.loaded = True
        app.gists = []
        rendered = json.dumps(app.build_nodes(), ensure_ascii=False)
        self.assertIn("已登录 GitHub：alice", rendered)
        self.assertIn("无法保存登录凭据", rendered)

    def test_cancel_stops_polling_and_keeps_no_credentials(self) -> None:
        fake = FakeOAuthClient(None)  # every poll returns authorization_pending
        app = self.make_app(fake)
        app.action_oauth_login()
        flow = app._oauth_flow
        self.assertIsNotNone(flow)
        thread = flow["thread"]
        self.assertTrue(thread.is_alive())
        app.action_oauth_cancel()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertIsNone(app._oauth_flow)
        self.assertIn("已取消", app.notice or "")
        self.assertIsNone(app.auth_error)
        self.assertIsNone(app.token_store.load())
        self.assertEqual(self.reloads, [])
        calls = len(fake.poll_calls)
        time.sleep(0.05)
        self.assertEqual(len(fake.poll_calls), calls, "poller kept running after cancel")

    def test_expired_or_invalid_refresh_clears_credentials(self) -> None:
        old = self.oauth_record("gho_old", "ghr_old")
        old["expires_at"] = int(time.time()) - 10
        fake = FakeOAuthClient(refresh_error=wg.OAuthError("bad_refresh_token", "revoked"))
        app = self.make_app(fake)
        app.token_store.save(old)
        app._oauth_record = old
        app._oauth_loaded = True
        self.assertIsNone(app.get_token())
        self.assertIn("过期", app.auth_error or "")
        self.assertIsNone(app.token_store.load())
        self.assertIsNone(app._oauth_record)
        self.assertIsNone(app._token_kind)
        self.assertEqual(fake.refresh_calls[0][0], "ghr_old")

    def test_refresh_updates_token_cache_and_store(self) -> None:
        old = self.oauth_record("gho_old", "ghr_old")
        old["expires_at"] = int(time.time()) - 10
        fresh = self.oauth_record("gho_new", "ghr_new")
        fresh["login"] = "alice"
        fake = FakeOAuthClient(refresh_result=fresh)
        app = self.make_app(fake)
        app.token_store.save(old)
        app._oauth_record = old
        app._oauth_loaded = True
        self.assertEqual(app.get_token(), "gho_new")
        self.assertEqual(app._token_kind, "oauth")
        self.assertEqual(fake.refresh_calls[0][0], "ghr_old")
        stored = app.token_store.load()
        self.assertEqual(stored["access_token"], "gho_new")
        self.assertEqual(stored["refresh_token"], "ghr_new")
        self.assertEqual(stored["login"], "alice")
        self.assertEqual(stored["client_id"], "cid-test")
        self.assertIsNone(app.auth_error)

    def test_api_retries_once_with_refreshed_token_after_401(self) -> None:
        old = self.oauth_record("gho_old", "ghr_old")
        fresh = self.oauth_record("gho_new", "ghr_new")
        fresh["login"] = "alice"
        fake = FakeOAuthClient(refresh_result=fresh)
        app = self.make_app(fake)
        app.token_store.save(old)
        app._oauth_record = old
        app._oauth_loaded = True
        app._token = "gho_old"
        app._token_kind = "oauth"

        calls: list[tuple] = []
        answers = [
            urllib.error.HTTPError("https://api.github.com/gists", 401, "Unauthorized",
                                   hdrs=None, fp=io.BytesIO(b'{"message":"Bad credentials"}')),
            _FakeHttpResponse([{"id": "gist-1"}]),
        ]

        def fake_urlopen(req, timeout=0):
            calls.append((req.full_url, req.get_header("Authorization")))
            answer = answers.pop(0)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        original = wg.urllib.request.urlopen
        wg.urllib.request.urlopen = fake_urlopen  # type: ignore[assignment]
        self.addCleanup(setattr, wg.urllib.request, "urlopen", original)
        result = app.api("/gists?per_page=100&page=1")
        self.assertEqual(result, [{"id": "gist-1"}])
        self.assertEqual(calls, [
            ("https://api.github.com/gists?per_page=100&page=1", "Bearer gho_old"),
            ("https://api.github.com/gists?per_page=100&page=1", "Bearer gho_new"),
        ])
        self.assertEqual(len(fake.refresh_calls), 1)
        self.assertEqual(app.token_store.load()["access_token"], "gho_new")
        self.assertIsNone(app.auth_error)


if __name__ == "__main__":
    unittest.main()
