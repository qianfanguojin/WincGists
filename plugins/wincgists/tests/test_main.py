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


TERMINAL_SYNC_STATES = {"synced", "conflict", "error", "blocked", "local", "unsynced"}


def wait_for_sync(app, key: str, states=TERMINAL_SYNC_STATES, timeout: float = 5.0) -> dict:
    """Block until the background sync worker settles on one of `states`."""
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = app.sync_status(key)
        if last is not None and last.get("state") in states:
            return last
        time.sleep(0.01)
    raise AssertionError(f"sync did not reach {states}: {last!r}")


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

    def test_list_item_is_compact_clickable_box(self) -> None:
        children = [wg.t("a"), wg.t("b", muted=True)]
        item = wg.list_item(children, click_id="gist:abc")
        self.assertEqual(item["type"], "box")
        self.assertEqual(item["direction"], "column")
        self.assertEqual(item["gap"], 0)
        self.assertNotIn("style", item)
        self.assertTrue(item["click"])
        self.assertEqual(item["id"], "gist:abc")
        self.assertIs(item["children"], children)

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
        self.assertEqual(payload["width"], "wide")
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

    def test_gist_list_uses_collapsible_tree(self) -> None:
        app = self.make_app()
        app.get_token = lambda **_: "x"  # type: ignore[method-assign]
        app.loaded = True
        app.gists = [
            {
                "id": "secret1", "description": "个人笔记", "public": False,
                "updated_at": "2026-12-25T01:00:00Z",
                "files": {"a.md": {}, "b.py": {}, "c.txt": {}},
            },
            {
                "id": "public1", "description": "共享脚本", "public": True,
                "updated_at": "2026-12-24T01:00:00Z",
                "files": {"share.py": {}},
            },
        ]
        nodes = app.build_list_nodes()
        # Regression: a top-level tree is painted edge-to-edge by Winc in a
        # docked page while the rest of the page stays in the centered text
        # column.  The list must therefore live in a constrained flush box.
        self.assertFalse(any(n.get("type") == "tree" for n in nodes))
        wrapper = next(n for n in nodes if n.get("style") == "flush")
        self.assertEqual(wrapper["type"], "box")
        self.assertEqual(wrapper["direction"], "column")
        self.assertEqual(len(wrapper["children"]), 1)
        tree = wrapper["children"][0]
        self.assertEqual(tree["type"], "tree")
        self.assertEqual(tree["id"], "gist-tree")
        self.assertEqual([item["id"] for item in tree["items"]],
                         ["treegist:secret1", "treegist:public1"])
        first, second = tree["items"]
        self.assertEqual(first["text"], "个人笔记")
        self.assertEqual(first["detail"],
                         "3 个文件 · " + wg._format_gist_relative_time("2026-12-25T01:00:00Z"))
        self.assertFalse(first["expanded"])
        self.assertEqual([child["id"] for child in first["items"]],
                         ["treefile:secret1:0", "treefile:secret1:1",
                          "treefile:secret1:2", "treeraw:secret1", "treedetail:secret1"])
        self.assertEqual([child["text"] for child in first["items"]],
                         ["a.md", "b.py", "c.txt", "复制 RAW 链接…", "详情与操作"])
        self.assertEqual(first["items"][0]["file"], "a.md")
        self.assertEqual(first["items"][3]["detail"], "选择文件")
        self.assertEqual(second["detail"],
                         "公开 · 1 个文件 · " + wg._format_gist_relative_time("2026-12-24T01:00:00Z"))
        self.assertNotIn("未列出", json.dumps(nodes, ensure_ascii=False))

    def test_gist_time_formats_to_seconds_in_local_time(self) -> None:
        from datetime import timedelta, timezone

        self.assertEqual(
            wg._format_gist_time("2026-12-25T01:02:03Z", tz=timezone.utc),
            "2026-12-25 01:02:03",
        )
        self.assertEqual(
            wg._format_gist_time("2026-12-25T01:02:03Z",
                                 tz=timezone(timedelta(hours=8))),
            "2026-12-25 09:02:03",
        )
        self.assertEqual(
            wg._format_gist_time("2026-12-25T01:02:03+00:00",
                                 tz=timezone(timedelta(hours=-5))),
            "2026-12-24 20:02:03",
        )
        local = wg._format_gist_time("2026-12-25T01:02:03Z")
        self.assertRegex(local, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        self.assertEqual(wg._format_gist_time(""), "")
        self.assertEqual(wg._format_gist_time(None), "")
        self.assertEqual(wg._format_gist_time("2026-12-25"), "2026-12-25")
        self.assertEqual(wg._format_gist_time("not-a-date"), "not-a-date")

    def test_gist_list_time_is_short_and_relative_like_github(self) -> None:
        from datetime import datetime, timedelta, timezone

        now = datetime(2027, 1, 1, 15, 30, 0, tzinfo=timezone.utc)  # Friday
        fmt = lambda value: wg._format_gist_relative_time(value, now=now, tz=timezone.utc)

        self.assertEqual(fmt("2027-01-01T01:02:03Z"), "今天 01:02:03")
        self.assertEqual(fmt("2026-12-31T23:58:00Z"), "昨天 23:58:00")
        self.assertEqual(fmt("2026-12-30T08:00:00Z"), "上周三 08:00:00")
        self.assertEqual(fmt("2026-12-27T20:48:00Z"), "上周日 20:48:00")
        self.assertEqual(fmt("2026-12-25T09:00:00Z"), "2026-12-25")
        self.assertEqual(fmt("2026-12-25"), "2026-12-25")
        self.assertEqual(fmt("not-a-date"), "not-a-date")
        self.assertEqual(fmt(""), "")

        # The day boundary follows the displayed local timezone (+08:00).
        tz8 = timezone(timedelta(hours=8))
        boundary_now = datetime(2026, 12, 31, 16, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(
            wg._format_gist_relative_time("2026-12-31T15:59:59Z",
                                          now=boundary_now, tz=tz8),
            "昨天 23:59:59",
        )
        self.assertEqual(
            wg._format_gist_relative_time("2026-12-31T16:00:00Z",
                                          now=boundary_now, tz=tz8),
            "今天 00:00:00",
        )

    def test_tree_click_dispatches_the_clicked_item(self) -> None:
        app = self.make_app()
        opened: list[tuple[str, int]] = []
        raw_picks: list[str] = []
        app.action_open_tree_file = lambda gid, index: opened.append((gid, index))  # type: ignore[method-assign]
        app.action_pick_raw_url = raw_picks.append  # type: ignore[method-assign]
        app.handle("winc/click", {"id": "gist-tree", "item": "treefile:abc123:2"})
        self.assertEqual(opened, [("abc123", 2)])
        app.handle("winc/click", {"id": "gist-tree", "item": "treeraw:abc123"})
        self.assertEqual(raw_picks, ["abc123"])
        app.handle("winc/click", {"id": "gist-tree", "item": "treegist:abc123"})
        self.assertEqual(opened, [("abc123", 2)])
        self.assertEqual(raw_picks, ["abc123"])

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
        self.assertIn("Secret · 仅链接可访问 · 1 个文件", compact)
        self.assertIn("更新于 " + wg._format_gist_time("2026-12-25T01:00:00Z"), compact)
        self.assertNotIn("未列出", compact)
        for hidden in ("删除此 Gist", "Fork 到我的账号", "添加当前编辑器为新文件", "删除 a.txt"):
            self.assertNotIn(hidden, compact)

        app.last_opened = ("abc", "a.txt")
        all_nodes = list(walk(app.build_detail_nodes()))
        sync = [n for n in all_nodes if n.get("id") == "detail:sync"]
        self.assertEqual(sync, [])
        compact = json.dumps(app.build_detail_nodes(), ensure_ascii=False)
        self.assertIn("当前文件：a.txt · 在编辑器按 Ctrl+S 保存会自动同步到 GitHub。", compact)

    def test_public_gist_detail_keeps_public_visibility_label(self) -> None:
        app = self.make_app()
        app.current_id = "abc"
        app.current = {
            "id": "abc", "description": "Notes", "public": True,
            "files": {"a.txt": {"content": "hello"}},
        }
        compact = json.dumps(app.build_detail_nodes(), ensure_ascii=False)
        self.assertIn("公开 · 1 个文件", compact)
        self.assertNotIn("Secret · 仅链接可访问", compact)

    def test_list_shows_quiet_current_file_hint_instead_of_sync_button(self) -> None:
        app = self.make_app()
        app.get_token = lambda **_: "x"  # type: ignore[method-assign]
        app.loaded = True
        app.gists = [{"id": "g1", "description": "Notes", "files": {"a.txt": {}}}]
        app.current_id = "g1"
        app.last_opened = ("g1", "a.txt")
        nodes = app.build_list_nodes()
        save_buttons = [
            n for n in nodes
            if n.get("type") == "button" and n.get("id") == "detail:sync"
        ]
        self.assertEqual(save_buttons, [])
        self.assertIn(
            "当前文件：a.txt · 在编辑器按 Ctrl+S 保存会自动同步到 GitHub。",
            json.dumps(nodes, ensure_ascii=False),
        )

    def test_list_hides_save_button_for_readonly_last_opened_file(self) -> None:
        app = self.make_app()
        app.get_token = lambda **_: "x"  # type: ignore[method-assign]
        app.loaded = True
        app.gists = [{"id": "g1", "description": "Notes", "files": {"big.txt": {}}}]
        app.current_id = "g1"
        app.last_opened = ("g1", "big.txt")
        key = wg.normalize_path(str(app.cache_path("g1", "big.txt")))
        app.readonly[key] = "GitHub 未返回完整文件内容"
        nodes = app.build_list_nodes()
        self.assertFalse(any(n.get("id") == "detail:sync" for n in nodes))
        compact = json.dumps(nodes, ensure_ascii=False)
        self.assertIn("只读，未启用同步", compact)
        self.assertIn("GitHub 未返回完整文件内容", compact)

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


class RawLinkPickerTests(unittest.TestCase):
    def make_app(self):
        app = wg.WincGistsApp()
        app.rpc = FakeRpc()
        app.tabs.add(1)
        app.loaded = True
        app.get_token = lambda **_: "tok"  # type: ignore[method-assign]
        app.gists = [{
            "id": "g1", "description": "笔记",
            "files": {
                "b.txt": {"raw_url": "https://raw.test/b", "size": 20},
                "a.md": {"raw_url": "https://raw.test/a", "size": 10},
            },
        }]
        return app

    def test_tree_pick_copies_raw_url_from_list_summary_without_network(self) -> None:
        app = self.make_app()
        app.api = mock.Mock(side_effect=AssertionError("network must not be used"))  # type: ignore[method-assign]
        app.ask_pick = mock.Mock(return_value=1)  # type: ignore[method-assign]
        with mock.patch.object(wg, "copy_text_to_clipboard", return_value=True) as copied:
            app.handle("winc/click", {"id": "treeraw:g1"})

        app.ask_pick.assert_called_once_with(
            "复制 RAW 链接 · 笔记",
            [
                {"label": "a.md", "detail": "10 B"},
                {"label": "b.txt", "detail": "20 B"},
            ],
            0,
        )
        copied.assert_called_once_with("https://raw.test/b")
        self.assertEqual(app.notice, "已复制 b.txt 的 RAW 链接。")
        self.assertEqual(app.notice_tone, "success")
        self.assertEqual(app.view, "list")
        renders = [p for m, p in app.rpc.sent if m == "winc/render"]
        self.assertIn("已复制 b.txt 的 RAW 链接。", json.dumps(renders[-1]["nodes"], ensure_ascii=False))

    def test_tree_pick_uses_prefetched_detail_when_available(self) -> None:
        app = self.make_app()
        app._remember_detail({
            "id": "g1",
            "files": {"only.txt": {"raw_url": "https://raw.test/only", "size": 7}},
        })
        app.ask_pick = mock.Mock(return_value=0)  # type: ignore[method-assign]
        with mock.patch.object(wg, "copy_text_to_clipboard", return_value=True) as copied:
            app.handle("winc/click", {"id": "treeraw:g1"})
        app.ask_pick.assert_called_once_with(
            "复制 RAW 链接 · 笔记",
            [{"label": "only.txt", "detail": "7 B"}],
            0,
        )
        copied.assert_called_once_with("https://raw.test/only")

    def test_tree_pick_falls_back_to_detail_api_when_summary_has_no_raw_url(self) -> None:
        app = self.make_app()
        app.gists[0]["files"] = {"a.md": {"size": 10}}
        detail = {"id": "g1", "files": {"a.md": {"raw_url": "https://raw.test/full", "size": 10}}}
        app.api = mock.Mock(return_value=detail)  # type: ignore[method-assign]
        app.ask_pick = mock.Mock(return_value=0)  # type: ignore[method-assign]
        with mock.patch.object(wg, "copy_text_to_clipboard", return_value=True) as copied:
            app.handle("winc/click", {"id": "treeraw:g1"})
        app.api.assert_called_once_with("/gists/g1")
        copied.assert_called_once_with("https://raw.test/full")
        self.assertEqual(app._cached_detail("g1"), detail)
        self.assertEqual(app.notice_tone, "success")

    def test_tree_pick_reports_missing_raw_url_and_honours_cancel(self) -> None:
        app = self.make_app()
        app.gists[0]["files"] = {"a.md": {"size": 10}}
        app.api = mock.Mock(side_effect=wg.GistError("offline"))  # type: ignore[method-assign]
        app.ask_pick = mock.Mock(return_value=0)  # type: ignore[method-assign]
        with mock.patch.object(wg, "copy_text_to_clipboard") as copied:
            app.handle("winc/click", {"id": "treeraw:g1"})
        copied.assert_not_called()
        self.assertIn("无法获取 a.md 的 RAW 链接", app.notice or "")
        self.assertEqual(app.notice_tone, "error")

        app = self.make_app()
        app.ask_pick = mock.Mock(return_value=None)  # type: ignore[method-assign]
        with mock.patch.object(wg, "copy_text_to_clipboard") as copied:
            app.handle("winc/click", {"id": "treeraw:g1"})
        copied.assert_not_called()
        self.assertIsNone(app.notice)


class DetailPrefetchTests(unittest.TestCase):
    def wait_for(self, predicate, timeout: float = 2.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.005)
        self.fail("condition was not met before timeout")

    def test_cached_detail_opens_tree_file_without_network(self) -> None:
        app = wg.WincGistsApp()
        app.rpc = FakeRpc()
        app.tabs.add(1)
        gid = "prefetch-open-file-test"
        app.get_token = lambda **_: "tok"  # type: ignore[method-assign]
        app.gists = [{"id": gid, "description": "notes", "files": {"a.txt": {}}}]
        app.loaded = True
        app._remember_detail({"id": gid, "files": {
            "a.txt": {"content": "hello", "truncated": False},
        }})
        app.api = mock.Mock(side_effect=AssertionError("network must not be used"))  # type: ignore[method-assign]

        app.action_open_tree_file(gid, 0)

        app.api.assert_not_called()
        self.assertEqual(app.view, "list")
        self.assertEqual(app.cache_path(gid, "a.txt").read_bytes(), b"hello")
        opens = [p for m, p in app.rpc.sent if m == "winc/openFile"]
        self.assertEqual(len(opens), 1)

    def test_open_gist_uses_cache_but_refresh_forces_network(self) -> None:
        app = wg.WincGistsApp()
        app.rpc = FakeRpc()
        gid = "prefetch-open-gist-test"
        cached = {"id": gid, "description": "cached", "files": {}}
        fresh = {"id": gid, "description": "fresh", "files": {}}
        app.gists = [{"id": gid, "description": "summary", "files": {}}]
        app.loaded = True
        app._remember_detail(cached)
        app.api = mock.Mock(return_value=fresh)  # type: ignore[method-assign]

        app.open_gist(gid)
        app.api.assert_not_called()
        self.assertEqual(app.current, cached)

        app.open_gist(gid, force=True)
        app.api.assert_called_once_with("/gists/" + gid)
        self.assertEqual(app.current, fresh)
        self.assertEqual(app._cached_detail(gid), fresh)

    def test_prefetch_workers_fill_cache_and_expand_prioritizes(self) -> None:
        app = wg.WincGistsApp()
        release = threading.Event()
        started: list[str] = []
        started_lock = threading.Lock()

        def fake_fetch(gid: str, token: str, base: str):
            with started_lock:
                started.append(gid)
            self.assertTrue(release.wait(2.0))
            self.assertEqual(token, "tok")
            self.assertEqual(base, "https://api.github.test")
            return {"id": gid, "files": {}}

        app._fetch_gist_detail_bg = fake_fetch  # type: ignore[method-assign]
        app._queue_detail_prefetch(["a", "b", "c", "d", "e", "f"], "tok",
                                   "https://api.github.test/")
        self.wait_for(lambda: len(started) >= wg.DETAIL_PREFETCH_WORKERS)
        self.assertEqual(set(started), {"a", "b", "c", "d"})

        # The first four workers are busy.  Expanding Gist "f" must move it
        # ahead of "e" in the remaining queue.
        app.handle("winc/change", {
            "id": "gist-tree", "item": "treegist:f",
            "property": "expanded", "value": True,
        })
        release.set()
        self.wait_for(lambda: all(app._cached_detail(g) for g in "abcdef"))
        self.assertLess(started.index("f"), started.index("e"))

    def test_cleared_prefetch_result_is_discarded(self) -> None:
        app = wg.WincGistsApp()
        release = threading.Event()
        started = threading.Event()

        def fake_fetch(gid: str, token: str, base: str):
            started.set()
            self.assertTrue(release.wait(2.0))
            return {"id": gid, "files": {}}

        app._fetch_gist_detail_bg = fake_fetch  # type: ignore[method-assign]
        app._queue_detail_prefetch(["stale"], "tok", "https://api.github.test")
        self.assertTrue(started.wait(1.0))
        app._clear_detail_prefetch()
        release.set()
        time.sleep(0.05)
        self.assertIsNone(app._cached_detail("stale"))

    def test_reload_starts_prefetch_and_change_only_prioritizes_expansion(self) -> None:
        app = wg.WincGistsApp()
        app.rpc = FakeRpc()
        app.gists = [{"id": "one", "files": {}}, {"id": "two", "files": {}}]
        app.get_token = lambda **_: "tok"  # type: ignore[method-assign]
        app._queue_detail_prefetch = mock.Mock()  # type: ignore[method-assign]
        app._start_detail_prefetch()
        app._queue_detail_prefetch.assert_not_called()  # FakeRpc is not the real transport

        app.rpc = wg.WincRpc()
        app._start_detail_prefetch()
        app._queue_detail_prefetch.assert_called_once_with(
            ["one", "two"], "tok", "https://api.github.com")

        app._prioritize_detail = mock.Mock()  # type: ignore[method-assign]
        app.handle("winc/change", {"item": "treegist:two", "property": "expanded", "value": True})
        app._prioritize_detail.assert_called_once_with("two")
        app.handle("winc/change", {"item": "treegist:one", "property": "expanded", "value": False})
        app.handle("winc/change", {"item": "treefile:one:0", "property": "expanded", "value": True})
        app._prioritize_detail.assert_called_once_with("two")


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
        app.tabs.add(1)
        app.get_token = lambda **_: "x"  # type: ignore[method-assign]
        app._token = "x"
        app.current_id = "abc"
        app.current = {"id": "abc", "files": {"a.txt": {"content": "hello", "truncated": False}}}
        app.action_open_file(0)
        opens = [params for method, params in app.rpc.sent if method == "winc/openFile"]
        self.assertEqual(len(opens), 1)
        self.assertEqual(opens[0]["view"], "text")
        self.assertEqual(Path(opens[0]["path"]).read_bytes(), b"hello")
        self.assertIsNone(app.error)
        self.assertIsNone(app.notice)
        renders = [params for method, params in app.rpc.sent if method == "winc/render"]
        self.assertNotIn("已请求在 Winc", json.dumps(renders[-1], ensure_ascii=False))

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

    def test_status_item_does_not_badge_inventory_count(self) -> None:
        app = wg.WincGistsApp()
        app.rpc = FakeRpc()
        app._token = "x"
        app.loaded = True
        app.gists = [{"id": "1"}, {"id": "2"}, {"id": "3"}]
        app.update_status()
        status = [p for m, p in app.rpc.sent if m == "winc/setStatus"]
        badge = [p for m, p in app.rpc.sent if m == "winc/setBadge"]
        self.assertEqual(status[0]["text"], "WinGists 3")
        self.assertEqual(status[0]["align"], "left")
        self.assertEqual(status[0]["tooltip"], "3 个 Gist（点击快速打开）")
        self.assertIsNone(badge[0]["badge"])

    def test_status_item_badges_only_actionable_errors(self) -> None:
        app = wg.WincGistsApp()
        app.rpc = FakeRpc()
        app._token = "x"
        app.loaded = True
        app.error = "network down"
        app.update_status()
        badge = [p for m, p in app.rpc.sent if m == "winc/setBadge"]
        self.assertIs(badge[0]["badge"], True)

    def test_status_bar_shows_cloud_save_result(self) -> None:
        app = wg.WincGistsApp()
        app.rpc = FakeRpc()
        app._token = "x"
        app.loaded = True
        app.gists = [{"id": "1"}]
        with app._sync_cond:
            rec = app._sync_set_locked(
                "/cache/notes.md", "g1", "notes.md", "synced", "已同步到 GitHub。")
            rec["at"] = time.mktime((2027, 1, 1, 22, 55, 0, 0, 0, -1))
        app.update_status()
        status = [p for m, p in app.rpc.sent if m == "winc/setStatus"]
        badge = [p for m, p in app.rpc.sent if m == "winc/setBadge"]
        self.assertEqual(status[-1]["text"], "WinGists ✓ 已保存到云端 · notes.md · 22:55")
        self.assertEqual(status[-1]["align"], "left")
        # Winc prefixes the tooltip with "WincGists: " itself; the plugin must
        # not repeat the name nor restate the success already in the label.
        self.assertEqual(status[-1]["tooltip"], "notes.md · 已保存到云端（22:55:00）")
        self.assertNotIn("WincGists", status[-1]["tooltip"])
        self.assertNotIn("已同步到 GitHub。", status[-1]["tooltip"])
        self.assertEqual(badge[-1]["tooltip"], status[-1]["tooltip"])
        self.assertIsNone(badge[-1]["badge"])

    def test_status_bar_shows_failure_and_conflict(self) -> None:
        app = wg.WincGistsApp()
        app.rpc = FakeRpc()
        app._token = "x"
        with app._sync_cond:
            app._sync_set_locked(
                "/cache/a.md", "g1", "a.md", "error",
                "网络错误。本地修改仍保留，可点「重试同步」。", error_kind="network")
        app.update_status()
        status = [p for m, p in app.rpc.sent if m == "winc/setStatus"][-1]
        badge = [p for m, p in app.rpc.sent if m == "winc/setBadge"][-1]
        self.assertTrue(status["text"].startswith("WinGists ✗ 保存失败 · a.md"))
        self.assertIn("网络错误", status["tooltip"])
        self.assertFalse(status["tooltip"].startswith("WincGists"))
        self.assertIs(badge["badge"], True)

        with app._sync_cond:
            app._sync_set_locked(
                "/cache/a.md", "g1", "a.md", "conflict",
                "远端在你上次同步之后又被修改，未自动覆盖。")
        app.rpc.sent.clear()
        app.update_status()
        status = [p for m, p in app.rpc.sent if m == "winc/setStatus"][-1]
        badge = [p for m, p in app.rpc.sent if m == "winc/setBadge"][-1]
        self.assertTrue(status["text"].startswith("WinGists ! 云端有冲突 · a.md"))
        self.assertIn("未自动覆盖", status["tooltip"])
        self.assertIs(badge["badge"], True)

    def test_status_bar_prefers_in_flight_sync_and_keeps_local_state(self) -> None:
        app = wg.WincGistsApp()
        app.rpc = FakeRpc()
        app._token = "x"
        with app._sync_cond:
            older = app._sync_set_locked(
                "/cache/a.md", "g1", "a.md", "synced", "已同步到 GitHub。")
            older["at"] = 100.0
            newer = app._sync_set_locked(
                "/cache/b.md", "g1", "b.md", "syncing", "正在检查远端版本并同步到 GitHub…")
            newer["at"] = 200.0
        app.update_status()
        status = [p for m, p in app.rpc.sent if m == "winc/setStatus"][-1]
        self.assertEqual(status["text"], "WinGists … 正在保存 · b.md")
        self.assertIn("正在检查远端版本", status["tooltip"])

        with app._sync_cond:
            newer["state"] = "local"
            newer["message"] = "已保存到本地缓存；自动同步已关闭。"
        app.rpc.sent.clear()
        app.update_status()
        status = [p for m, p in app.rpc.sent if m == "winc/setStatus"][-1]
        self.assertTrue(status["text"].startswith("WinGists • 仅保存到本地 · b.md"))
        self.assertIn("自动同步已关闭", status["tooltip"])

    def test_status_bar_truncates_long_names_to_host_limit(self) -> None:
        rec = {"state": "synced", "name": "x" * 200, "at": time.time(),
               "message": "已同步到 GitHub。"}
        text = wg._sync_status_bar_text(rec)
        self.assertLessEqual(len(text), wg.STATUS_BAR_TEXT_LIMIT)
        self.assertTrue(text.startswith("WinGists ✓ 已保存到云端 · "))
        self.assertTrue(text.endswith("…"))

    def test_sync_tooltip_keeps_extra_detail_for_non_plain_results(self) -> None:
        rec = {"state": "synced", "name": "a.md", "at": time.time(),
               "message": "已用本地版本覆盖远端并同步到 GitHub。"}
        tip = wg._sync_status_bar_tooltip(rec)
        self.assertTrue(tip.startswith("a.md · 已保存到云端（"))
        self.assertIn("已用本地版本覆盖远端并同步到 GitHub。", tip)
        self.assertNotIn("WincGists", tip)
        # Discarding local edits is reported as restored, without restating
        # the same fact in the message.
        rec = {"state": "synced", "name": "a.md", "at": time.time(),
               "message": "已放弃本地修改，本地缓存已恢复为 GitHub 上的版本。"}
        tip = wg._sync_status_bar_tooltip(rec)
        self.assertTrue(tip.startswith("a.md · 已恢复云端版本（"))
        self.assertNotIn("已放弃本地修改", tip)

    def test_status_bar_does_not_claim_discard_as_cloud_save(self) -> None:
        rec = {"state": "synced", "name": "a.md", "at": time.time(),
               "message": "已放弃本地修改，本地缓存已恢复为 GitHub 上的版本。"}
        text = wg._sync_status_bar_text(rec)
        self.assertIn("已恢复云端版本", text)
        self.assertNotIn("已保存到云端", text)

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
        # winc/readFile(unsaved): the editor buffer equals what was saved.
        app.rpc.request = mock.Mock(return_value={"text": editor.get("text")})  # type: ignore[method-assign]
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
        cache = Path(path)
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(b"edited")
        calls: list[tuple] = []

        def transport(base, token, gist_path, method="GET", payload=None, timeout=30):
            calls.append((gist_path, method, payload))
            if method == "GET":
                return {"id": "gid-a", "files": {"notes.md": {"content": "base", "truncated": False}}}
            return {"id": "gid-a", "files": {"notes.md": {"content": "edited", "truncated": False}}}

        with mock.patch.object(wg, "github_request_json", side_effect=transport):
            app.action_sync_current()
            rec = wait_for_sync(app, key, {"synced"})
        self.assertEqual(calls, [("/gists/gid-a", "GET", None),
                                  ("/gists/gid-a", "PATCH",
                                  {"files": {"notes.md": {"content": "edited"}}})])
        self.assertEqual(rec["message"], "已同步到 GitHub。")
        self.assertEqual(app.opened_bases[key], wg.file_sha256(b"edited"))

    def test_saving_truncated_remote_uses_raw_url_for_verification(self) -> None:
        path = str(wg.CACHE_ROOT / "gid-a" / "big.txt")
        app = self.make_app({"path": path, "text": "edited"})
        key = wg.normalize_path(path)
        app.opened[key] = ("gid-a", "big.txt")
        app.opened_bases[key] = wg.file_sha256(b"base")
        cache = Path(path)
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(b"edited")
        remote_file = {
            "content": "PART", "truncated": True, "size": 4,
            "raw_url": "https://raw.example.test/big.txt",
        }
        calls: list[tuple] = []

        def transport(base, token, gist_path, method="GET", payload=None, timeout=30):
            calls.append((gist_path, method, payload))
            if method == "GET":
                return {"id": "gid-a", "files": {"big.txt": remote_file}}
            return {"id": "gid-a"}

        with mock.patch.object(wg, "fetch_full_gist_file", return_value=b"base") as full:
            with mock.patch.object(wg, "github_request_json", side_effect=transport):
                app.action_sync_current()
                rec = wait_for_sync(app, key, {"synced"})
        full.assert_called_once_with(remote_file)
        self.assertEqual(calls[-1], ("/gists/gid-a", "PATCH",
                                     {"files": {"big.txt": {"content": "edited"}}}))
        self.assertEqual(rec["message"], "已同步到 GitHub。")

    def test_saving_truncated_remote_without_raw_content_is_refused(self) -> None:
        path = str(wg.CACHE_ROOT / "gid-a" / "big.txt")
        app = self.make_app({"path": path, "text": "edited"})
        key = wg.normalize_path(path)
        app.opened[key] = ("gid-a", "big.txt")
        app.opened_bases[key] = wg.file_sha256(b"base")
        cache = Path(path)
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(b"edited")
        calls: list[tuple] = []

        def transport(base, token, gist_path, method="GET", payload=None, timeout=30):
            calls.append((gist_path, method, payload))
            return {"id": "gid-a", "files": {"big.txt": {
                "content": "PART", "truncated": True, "size": 4,
                "raw_url": "https://raw.example.test/big.txt",
            }}}

        with mock.patch.object(wg, "fetch_full_gist_file", return_value=None):
            with mock.patch.object(wg, "github_request_json", side_effect=transport):
                app.action_sync_current()
                rec = wait_for_sync(app, key, {"error"})
        self.assertEqual(calls, [("/gists/gid-a", "GET", None)])
        self.assertEqual(rec["error_kind"], "truncated")
        self.assertIn("无法通过 raw_url 取得完整内容", rec["message"])
        self.assertEqual(cache.read_bytes(), b"edited")

    def test_editor_from_another_gist_is_blocked(self) -> None:
        path = str(wg.CACHE_ROOT / "gid-b" / "notes.md")
        app = self.make_app({"path": path, "text": "belongs to b"})
        app.view = "detail"
        app.opened[wg.normalize_path(path)] = ("gid-b", "notes.md")
        app.api = lambda *a, **k: self.fail("must not call the API")  # type: ignore[method-assign]
        app.action_sync_current()
        self.assertIn("另一个 Gist", app.error or "")

    def test_list_view_can_save_last_opened_gist_even_if_current_id_differs(self) -> None:
        path = str(wg.CACHE_ROOT / "gid-b" / "notes.md")
        app = self.make_app({"path": path, "text": "edited"})
        app.view = "list"
        app.current_id = "gid-a"
        key = wg.normalize_path(path)
        app.opened[key] = ("gid-b", "notes.md")
        app.opened_bases[key] = wg.file_sha256(b"base")
        cache = Path(path)
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(b"edited")
        calls: list[tuple] = []

        def transport(base, token, gist_path, method="GET", payload=None, timeout=30):
            calls.append((gist_path, method, payload))
            if method == "GET":
                return {"id": "gid-b", "files": {"notes.md": {"content": "base", "truncated": False}}}
            return {"id": "gid-b"}

        with mock.patch.object(wg, "github_request_json", side_effect=transport):
            app.action_sync_current()
            rec = wait_for_sync(app, key, {"synced"})
        self.assertIsNone(app.error)
        self.assertEqual(rec["message"], "已同步到 GitHub。")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][0:2], ("/gists/gid-b", "PATCH"))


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
        app.get_token = lambda **_: "x"  # type: ignore[method-assign]
        calls: list[tuple] = []

        def transport(base, token, gist_path, method="GET", payload=None, timeout=30):
            calls.append((gist_path, method, payload))
            if method == "GET":
                return {"id": gid, "files": {"notes.md": {"content": "base", "truncated": False}}}
            return {"id": gid}

        with mock.patch.object(wg, "github_request_json", side_effect=transport):
            app.action_sync_current()
            rec = wait_for_sync(app, wg.normalize_path(str(path)), {"synced"})
        app.ask_pick.assert_not_called()
        self.assertIn(("/gists/" + gid, "PATCH",
                       {"files": {"notes.md": {"content": "local edit"}}}), calls)
        self.assertEqual(rec["message"], "已同步到 GitHub。")

    def test_dirty_editor_blocks_remote_refresh_and_keeps_baseline(self) -> None:
        app = self.make_app()
        gid = "dirty-editor-refresh-test"
        app.current_id = gid
        app.current = {"id": gid, "files": {
            "notes.md": {"content": "remote new", "truncated": False},
        }}
        path = app.cache_path(gid, "notes.md")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"base")
        app.record_cache_base(gid, "notes.md", b"base")
        key = wg.normalize_path(str(path))
        app.rpc.request = mock.Mock(return_value={"text": "base + unsaved"})  # type: ignore[method-assign]
        app.get_editor = lambda **_: {  # type: ignore[method-assign]
            "path": str(path), "text": "base + unsaved", "modified": True,
        }

        app.action_open_file(0)

        self.assertEqual(path.read_bytes(), b"base")
        self.assertEqual(app._cache_base(gid, "notes.md"), wg.file_sha256(b"base"))
        self.assertEqual(app.opened_bases[key], wg.file_sha256(b"base"))
        self.assertIn("未保存", app.notice or "")

        # The editor buffer still holds unsaved text while the cache on disk
        # is the old "base": manual sync must refuse and upload nothing.
        app.ask_pick = mock.Mock(return_value=0)  # type: ignore[method-assign]
        transport = mock.Mock()
        with mock.patch.object(wg, "github_request_json", transport):
            app.action_sync_current()
        app.ask_pick.assert_not_called()
        transport.assert_not_called()
        self.assertIn("未保存", app.error or "")
        self.assertIsNone(app.sync_status(key))
        self.assertEqual(path.read_bytes(), b"base")

    def test_clean_editor_refreshes_remote_and_advances_baseline(self) -> None:
        app = self.make_app()
        gid = "clean-editor-refresh-test"
        app.current_id = gid
        app.current = {"id": gid, "files": {
            "notes.md": {"content": "remote new", "truncated": False},
        }}
        path = app.cache_path(gid, "notes.md")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"base")
        app.record_cache_base(gid, "notes.md", b"base")
        key = wg.normalize_path(str(path))
        app.rpc.request = mock.Mock(return_value={"text": "base"})  # type: ignore[method-assign]
        app.get_editor = lambda **_: {  # type: ignore[method-assign]
            "path": str(path), "text": "base", "modified": False,
        }

        app.action_open_file(0)

        self.assertEqual(path.read_bytes(), b"remote new")
        self.assertEqual(app._cache_base(gid, "notes.md"), wg.file_sha256(b"remote new"))
        self.assertEqual(app.opened_bases[key], wg.file_sha256(b"remote new"))
        self.assertIn("已把最新版本同步到本地缓存", app.notice or "")

    def test_opening_local_version_keeps_old_remote_baseline(self) -> None:
        app = self.make_app()
        gid = "both-changed-local-pick-test"
        app.current_id = gid
        app.current = {"id": gid, "files": {
            "notes.md": {"content": "remote new", "truncated": False},
        }}
        path = app.cache_path(gid, "notes.md")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"local draft")
        app.record_cache_base(gid, "notes.md", b"base")
        key = wg.normalize_path(str(path))
        app.ask_pick = mock.Mock(return_value=1)  # type: ignore[method-assign]

        app.action_open_file(0)

        self.assertEqual(path.read_bytes(), b"local draft")
        self.assertEqual(app.opened_bases[key], wg.file_sha256(b"base"))
        self.assertIn("已保留本地内容", app.notice or "")

    def test_dirty_check_reads_unsaved_buffer(self) -> None:
        app = self.make_app()
        path = app.cache_path("dirty-check-test", "notes.md")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"base")
        calls: list[tuple] = []

        def request(method: str, params=None):
            calls.append((method, params))
            return {"text": "base + unsaved"}

        app.rpc.request = request  # type: ignore[method-assign]

        self.assertTrue(app.editor_has_unsaved_changes(path))
        self.assertEqual(calls, [("winc/readFile", {"path": str(path), "unsaved": True})])

    def test_dirty_check_accepts_identical_clean_buffer(self) -> None:
        app = self.make_app()
        path = app.cache_path("clean-check-test", "notes.md")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"base")
        app.rpc.request = lambda method, params=None: {"text": "base"}  # type: ignore[method-assign]

        self.assertFalse(app.editor_has_unsaved_changes(path))

    def test_dirty_check_is_conservative_when_buffer_is_unreadable(self) -> None:
        app = self.make_app()
        path = app.cache_path("unreadable-check-test", "notes.md")
        app.opened[wg.normalize_path(str(path))] = ("gid-a", "notes.md")
        app.get_editor = lambda **_: None  # type: ignore[method-assign]

        def request(method: str, params=None):
            raise wg.RpcError("not readable")

        app.rpc.request = request  # type: ignore[method-assign]

        self.assertTrue(app.editor_has_unsaved_changes(path))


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


def collect_button_ids(nodes: list[dict]) -> list[str]:
    """Button ids in a node tree, including buttons nested inside boxes."""
    out: list[str] = []
    for node in nodes:
        if node.get("type") == "button" and isinstance(node.get("id"), str):
            out.append(node["id"])
        for child in node.get("children") or []:
            out.extend(collect_button_ids([child]))
        for item in node.get("items") or []:
            out.extend(collect_button_ids(item.get("items") or []))
    return out


class FakeTransport:
    """Stand-in for wg.github_request_json: one Gist file on a fake GitHub."""

    def __init__(self, remote: bytes = b"base", name: str = "notes.md", gid: str = "gid",
                 patch_updated_at: str | None = None):
        self.remote = remote
        self.name = name
        self.gid = gid
        self.patch_updated_at = patch_updated_at
        self.calls: list[tuple] = []
        self.lock = threading.Lock()
        self.get_error: BaseException | None = None
        self.patch_error: BaseException | None = None
        self.patch_result: dict | None = None
        self.get_started: threading.Event | None = None
        self.release_get: threading.Event | None = None

    def __call__(self, base, token, gist_path, method="GET", payload=None, timeout=30):
        with self.lock:
            self.calls.append((gist_path, method, payload, token))
        if method == "GET":
            if self.get_error is not None:
                raise self.get_error
            if self.get_started is not None:
                self.get_started.set()
            if self.release_get is not None:
                assert self.release_get.wait(5), "test never released GET"
            return {"id": self.gid, "files": {
                self.name: {"content": self.remote.decode("utf-8"), "truncated": False},
            }}
        if self.patch_error is not None:
            raise self.patch_error
        content = payload["files"][self.name]["content"]
        self.remote = content.encode("utf-8")
        if self.patch_result is not None:
            return self.patch_result
        result = {"id": self.gid, "files": {
            self.name: {"content": content, "truncated": False},
        }}
        if self.patch_updated_at is not None:
            result["updated_at"] = self.patch_updated_at
        return result

    def methods(self) -> list[str]:
        return [c[1] for c in self.calls]

    def patches(self) -> list[dict]:
        return [c[2] for c in self.calls if c[1] == "PATCH"]


class AutoSyncTests(unittest.TestCase):
    """Saving in the editor (winc/documentSaved) syncs the cache to GitHub."""

    def make_app(self, *, token: str | None = "tok", settings: dict | None = None):
        app = wg.WincGistsApp()
        app.rpc = FakeRpc()
        app.tabs.add(1)
        cfg = {"apiBase": "https://api.github.com"}
        if settings:
            cfg.update(settings)
        app.handle("winc/initialize", {"settings": cfg})
        app.get_token = lambda **_: token  # type: ignore[method-assign]
        app._token = token
        self.gid = "as-" + self._testMethodName[-34:]
        self.addCleanup(lambda: app._reset_sync(clear_records=True))
        return app

    def track(self, app, name: str = "notes.md", *, base: bytes = b"base",
              disk: bytes | None = None):
        """Register the file as opened from this plugin's cache."""
        gid = self.gid
        app.current_id = gid
        app.current = {"id": gid, "files": {
            name: {"content": base.decode("utf-8"), "truncated": False},
        }}
        path = app.cache_path(gid, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(base if disk is None else disk)
        app.record_cache_base(gid, name, base)
        key = wg.normalize_path(str(path))
        app.opened[key] = (gid, name)
        app.opened_bases[key] = wg.file_sha256(base)
        app.last_opened = (gid, name)
        return key, path

    def editor_rpc(self, path, text: str):
        def request(method: str, params=None):
            if method == "winc/getEditor":
                return {"path": str(path), "text": text}
            if method == "winc/readFile":
                return {"text": text}
            raise AssertionError(f"unexpected request: {method}")
        return request

    def test_document_saved_auto_syncs_saved_file(self) -> None:
        app = self.make_app()
        key, path = self.track(app)
        path.write_bytes(b"edited v1")
        t = FakeTransport(gid=self.gid)
        with mock.patch.object(wg, "github_request_json", side_effect=t):
            app.handle("winc/documentSaved", {"path": str(path)})
            rec = wait_for_sync(app, key, {"synced"})
        self.assertEqual(t.methods(), ["GET", "PATCH"])
        self.assertEqual(t.calls[0][0], f"/gists/{self.gid}")
        self.assertEqual(t.calls[0][3], "tok")
        self.assertEqual(t.patches(), [{"files": {"notes.md": {"content": "edited v1"}}}])
        self.assertEqual(rec["message"], "已同步到 GitHub。")
        self.assertEqual(app.opened_bases[key], wg.file_sha256(b"edited v1"))
        self.assertEqual(app._cache_base(self.gid, "notes.md"), wg.file_sha256(b"edited v1"))
        self.assertEqual(path.read_bytes(), b"edited v1")

    def test_status_bar_reports_save_progress_and_cloud_result_with_page_closed(self) -> None:
        app = self.make_app()
        app.tabs.clear()  # sidebar page closed: only the status item can update
        key, path = self.track(app)
        path.write_bytes(b"edited v1")
        t = FakeTransport(gid=self.gid)
        t.get_started = threading.Event()
        t.release_get = threading.Event()

        def last_status() -> dict:
            items = [p for m, p in app.rpc.sent if m == "winc/setStatus"]
            return items[-1] if items else {}

        with mock.patch.object(wg, "github_request_json", side_effect=t):
            app.handle("winc/documentSaved", {"path": str(path)})
            self.assertTrue(t.get_started.wait(5), "upload never started")
            self.assertIn("正在保存", last_status().get("text", ""))
            self.assertNotIn("winc/render", [m for m, _ in app.rpc.sent])
            t.release_get.set()
            rec = wait_for_sync(app, key, {"synced"})
            deadline = time.time() + 5
            while time.time() < deadline and "已保存到云端" not in last_status().get("text", ""):
                time.sleep(0.02)
        self.assertEqual(rec["state"], "synced")
        status = last_status()
        self.assertIn("已保存到云端", status["text"])
        self.assertIn("notes.md", status["text"])
        self.assertIn("notes.md", status["tooltip"])
        self.assertIn("已保存到云端", status["tooltip"])
        self.assertNotIn("已同步到 GitHub。", status["tooltip"])
        self.assertNotIn("WincGists", status["tooltip"])

    def test_document_saved_for_unrelated_path_is_ignored(self) -> None:
        app = self.make_app()
        self.track(app)
        t = FakeTransport(gid=self.gid)
        app.rpc.sent.clear()
        with mock.patch.object(wg, "github_request_json", side_effect=t):
            app.handle("winc/documentSaved", {"path": str(ROOT / "main.py")})
        self.assertEqual(t.calls, [])
        with app._sync_cond:
            self.assertEqual(app._sync_records, {})
        self.assertEqual(app.rpc.sent, [])

    def test_auto_sync_disabled_keeps_local_until_manual_sync(self) -> None:
        app = self.make_app(settings={"autoSyncOnSave": False})
        key, path = self.track(app)
        path.write_bytes(b"edited v1")
        t = FakeTransport(gid=self.gid)
        with mock.patch.object(wg, "github_request_json", side_effect=t):
            app.handle("winc/documentSaved", {"path": str(path)})
            rec = wait_for_sync(app, key, {"local"})
            self.assertEqual(t.calls, [])
            self.assertIn("已保存到本地缓存", rec["message"])
            compact = json.dumps(app.build_list_nodes(), ensure_ascii=False)
            self.assertIn("仅保存到本地", compact)
            self.assertIn("立即同步", compact)
            # Manual sync still uploads the saved cache while the setting is off.
            app.rpc.request = mock.Mock(side_effect=self.editor_rpc(path, "edited v1"))  # type: ignore[method-assign]
            app.on_click("detail:sync")
            rec = wait_for_sync(app, key, {"synced"})
        self.assertEqual(t.methods(), ["GET", "PATCH"])
        self.assertEqual(t.remote, b"edited v1")
        self.assertEqual(rec["message"], "已同步到 GitHub。")

    def test_manual_sync_refuses_unsaved_editor_buffer(self) -> None:
        app = self.make_app()
        key, path = self.track(app)
        path.write_bytes(b"edited v1")
        t = FakeTransport(gid=self.gid)
        app.rpc.request = mock.Mock(side_effect=self.editor_rpc(path, "unsaved v2"))  # type: ignore[method-assign]
        with mock.patch.object(wg, "github_request_json", side_effect=t):
            app.on_click("detail:sync")
        self.assertEqual(t.calls, [])
        self.assertIsNone(app.sync_status(key))
        self.assertIn("未保存", app.error or "")
        self.assertEqual(path.read_bytes(), b"edited v1")

    def test_remote_already_equal_is_synced_without_patch(self) -> None:
        app = self.make_app()
        key, path = self.track(app)
        path.write_bytes(b"same")
        t = FakeTransport(remote=b"same", gid=self.gid)
        with mock.patch.object(wg, "github_request_json", side_effect=t):
            app.handle("winc/documentSaved", {"path": str(path)})
            rec = wait_for_sync(app, key, {"synced"})
        self.assertEqual(t.methods(), ["GET"])
        self.assertEqual(rec["message"], "远端内容已与本地一致。")
        self.assertEqual(app.opened_bases[key], wg.file_sha256(b"same"))

    def test_remote_change_creates_conflict_and_overwrite_resolves(self) -> None:
        app = self.make_app()
        key, path = self.track(app)
        path.write_bytes(b"local edit")
        t = FakeTransport(remote=b"remote new", gid=self.gid)
        with mock.patch.object(wg, "github_request_json", side_effect=t):
            app.handle("winc/documentSaved", {"path": str(path)})
            rec = wait_for_sync(app, key, {"conflict"})
            self.assertEqual(t.methods(), ["GET"])
            self.assertIn("远端在你上次同步之后又被修改", rec["message"])
            self.assertEqual(rec["conflict"]["remote_bytes"], b"remote new")
            sid = rec["sid"]
            nodes = app.build_list_nodes()
            compact = json.dumps(nodes, ensure_ascii=False)
            self.assertIn("远端已修改，等待处理", compact)
            ids = collect_button_ids(nodes)
            self.assertIn(f"sync:overwrite:{sid}", ids)
            self.assertIn(f"sync:discard:{sid}", ids)
            self.assertIn(f"sync:cancel:{sid}", ids)
            self.assertNotIn("detail:sync", ids)
            app.on_click(f"sync:overwrite:{sid}")
            rec = wait_for_sync(app, key, {"synced"})
        self.assertEqual(t.methods(), ["GET", "GET", "PATCH"])
        self.assertEqual(t.patches(), [{"files": {"notes.md": {"content": "local edit"}}}])
        self.assertEqual(t.remote, b"local edit")
        self.assertEqual(rec["message"], "已用本地版本覆盖远端并同步到 GitHub。")
        self.assertEqual(app.opened_bases[key], wg.file_sha256(b"local edit"))
        self.assertEqual(path.read_bytes(), b"local edit")

    def test_conflict_discard_restores_remote_bytes_locally(self) -> None:
        app = self.make_app()
        key, path = self.track(app)
        path.write_bytes(b"local edit")
        t = FakeTransport(remote=b"remote new", gid=self.gid)
        with mock.patch.object(wg, "github_request_json", side_effect=t):
            app.handle("winc/documentSaved", {"path": str(path)})
            rec = wait_for_sync(app, key, {"conflict"})
            app.on_click(f"sync:discard:{rec['sid']}")
        self.assertEqual(t.methods(), ["GET"])
        self.assertEqual(path.read_bytes(), b"remote new")
        self.assertEqual(app._cache_base(self.gid, "notes.md"), wg.file_sha256(b"remote new"))
        self.assertEqual(app.opened_bases[key], wg.file_sha256(b"remote new"))
        rec = app.sync_status(key)
        self.assertEqual(rec["state"], "synced")
        self.assertIn("已放弃本地修改", rec["message"])
        self.assertIn("已放弃 notes.md 的本地修改", app.notice or "")

    def test_conflict_cancel_keeps_local_edits(self) -> None:
        app = self.make_app()
        key, path = self.track(app)
        path.write_bytes(b"local edit")
        t = FakeTransport(remote=b"remote new", gid=self.gid)
        with mock.patch.object(wg, "github_request_json", side_effect=t):
            app.handle("winc/documentSaved", {"path": str(path)})
            rec = wait_for_sync(app, key, {"conflict"})
            app.on_click(f"sync:cancel:{rec['sid']}")
        self.assertEqual(t.methods(), ["GET"])
        self.assertEqual(path.read_bytes(), b"local edit")
        rec = app.sync_status(key)
        self.assertEqual(rec["state"], "unsynced")
        self.assertIn("已取消同步", rec["message"])
        self.assertIn("已取消同步", app.notice or "")
        compact = json.dumps(app.build_list_nodes(), ensure_ascii=False)
        self.assertIn("未同步", compact)
        self.assertIn(f"sync:retry:{rec['sid']}", compact)

    def test_network_error_keeps_local_and_retry_succeeds(self) -> None:
        app = self.make_app()
        key, path = self.track(app)
        path.write_bytes(b"local edit")
        t = FakeTransport(gid=self.gid)
        t.get_error = wg.GistError("网络错误：timed out")
        with mock.patch.object(wg, "github_request_json", side_effect=t):
            app.handle("winc/documentSaved", {"path": str(path)})
            rec = wait_for_sync(app, key, {"error"})
            self.assertEqual(rec["error_kind"], "network")
            self.assertIn("本地修改仍保留，可点「重试同步」", rec["message"])
            self.assertEqual(path.read_bytes(), b"local edit")
            sid = rec["sid"]
            compact = json.dumps(app.build_list_nodes(), ensure_ascii=False)
            self.assertIn("同步失败", compact)
            self.assertIn(f"sync:retry:{sid}", compact)
            t.get_error = None
            app.on_click(f"sync:retry:{sid}")
            rec = wait_for_sync(app, key, {"synced"})
        self.assertEqual(t.remote, b"local edit")
        self.assertEqual(rec["message"], "已同步到 GitHub。")

    def test_auth_error_is_reported_and_retry_syncs(self) -> None:
        app = self.make_app()
        key, path = self.track(app)
        path.write_bytes(b"local edit")
        t = FakeTransport(gid=self.gid)
        t.get_error = wg.GistApiError("GitHub API 401: Bad credentials", status=401)
        with mock.patch.object(wg, "github_request_json", side_effect=t):
            app.handle("winc/documentSaved", {"path": str(path)})
            rec = wait_for_sync(app, key, {"error"})
            self.assertEqual(rec["error_kind"], "auth")
            self.assertIn("重新登录后点「重试同步」", rec["message"])
            self.assertIn("本地修改仍保留", rec["message"])
            t.get_error = None
            app.on_click(f"sync:retry:{rec['sid']}")
            rec = wait_for_sync(app, key, {"synced"})
        self.assertEqual(t.remote, b"local edit")
        self.assertEqual(rec["state"], "synced")

    def test_missing_login_reports_auth_error_without_network(self) -> None:
        app = self.make_app(token=None)
        key, path = self.track(app)
        path.write_bytes(b"edited")
        t = FakeTransport(gid=self.gid)
        with mock.patch.object(wg, "github_request_json", side_effect=t):
            app.handle("winc/documentSaved", {"path": str(path)})
            rec = wait_for_sync(app, key, {"error"})
        self.assertEqual(t.calls, [])
        self.assertEqual(rec["error_kind"], "auth")
        self.assertIn("尚未登录 GitHub", rec["message"])
        self.assertEqual(path.read_bytes(), b"edited")

    def test_readonly_file_is_never_uploaded(self) -> None:
        app = self.make_app()
        key, path = self.track(app)
        path.write_bytes(b"partial")
        app.readonly[key] = "GitHub 未返回完整文件内容"
        t = FakeTransport(gid=self.gid)
        with mock.patch.object(wg, "github_request_json", side_effect=t):
            app.handle("winc/documentSaved", {"path": str(path)})
            rec = wait_for_sync(app, key, {"blocked"})
            self.assertEqual(rec["error_kind"], "readonly")
            self.assertIn("只读", rec["message"])
            app.rpc.request = mock.Mock(side_effect=self.editor_rpc(path, "partial"))  # type: ignore[method-assign]
            app.on_click("detail:sync")
        self.assertEqual(t.calls, [])
        self.assertIn("当前为只读", app.error or "")
        self.assertEqual(path.read_bytes(), b"partial")

    def test_rapid_saves_rerun_and_latest_content_wins(self) -> None:
        app = self.make_app()
        key, path = self.track(app)
        t = FakeTransport(gid=self.gid)
        t.get_started = threading.Event()
        t.release_get = threading.Event()
        with mock.patch.object(wg, "github_request_json", side_effect=t):
            path.write_bytes(b"v1")
            app.handle("winc/documentSaved", {"path": str(path)})
            self.assertTrue(t.get_started.wait(5), "worker never started the first GET")
            # A second save lands while the first pass is still in flight.
            path.write_bytes(b"v2")
            app.handle("winc/documentSaved", {"path": str(path)})
            t.release_get.set()
            rec = wait_for_sync(app, key, {"synced"})
        self.assertEqual(t.remote, b"v2")
        self.assertEqual([p["files"]["notes.md"]["content"] for p in t.patches()], ["v1", "v2"])
        self.assertEqual(t.methods(), ["GET", "PATCH", "GET", "PATCH"])
        self.assertEqual(rec["message"], "已同步到 GitHub。")
        self.assertEqual(app.opened_bases[key], wg.file_sha256(b"v2"))
        self.assertEqual(app._cache_base(self.gid, "notes.md"), wg.file_sha256(b"v2"))
        self.assertEqual(path.read_bytes(), b"v2")

    def test_settings_toggle_keeps_session_but_api_base_change_resets_sync(self) -> None:
        app = self.make_app()
        key, path = self.track(app)
        path.write_bytes(b"edited")
        t = FakeTransport(gid=self.gid)
        with mock.patch.object(wg, "github_request_json", side_effect=t):
            app.handle("winc/documentSaved", {"path": str(path)})
            wait_for_sync(app, key, {"synced"})
        app.gists = [{"id": "x", "files": {}}]
        app.loaded = True
        app.handle("winc/settingsChanged", {"settings": {
            "apiBase": "https://api.github.com", "autoSyncOnSave": False}})
        self.assertTrue(app.loaded)
        self.assertEqual(app.gists, [{"id": "x", "files": {}}])
        self.assertIsNotNone(app.sync_status(key))
        app.tabs.clear()  # no automatic reload against a fake API base
        app.handle("winc/settingsChanged", {"settings": {
            "apiBase": "https://example.test", "autoSyncOnSave": False}})
        self.assertFalse(app.loaded)
        self.assertEqual(app.gists, [])
        self.assertIsNone(app.sync_status(key))
        # Stale results from the old epoch must never touch the new state.
        with app._sync_cond:
            self.assertEqual(app._sync_records, {})
            self.assertEqual(list(app._sync_queue), [])

    def test_sync_refreshes_updated_at_in_list_and_detail_immediately(self) -> None:
        app = self.make_app()
        key, path = self.track(app)
        old = "2026-12-31T10:00:00Z"
        other_old = "2026-12-20T10:00:00Z"
        new = "2027-01-01T15:30:05Z"
        app.current["updated_at"] = old
        app.gists = [
            {"id": self.gid, "description": "notes", "updated_at": old,
             "files": {"notes.md": {"size": 4}}},
            {"id": "other-gist", "description": "other", "updated_at": other_old, "files": {}},
        ]
        app.loaded = True
        path.write_bytes(b"edited v1")
        t = FakeTransport(gid=self.gid, patch_updated_at=new)
        with mock.patch.object(wg, "github_request_json", side_effect=t):
            app.handle("winc/documentSaved", {"path": str(path)})
            rec = wait_for_sync(app, key, {"synced"})
        self.assertEqual(rec["message"], "已同步到 GitHub。")
        self.assertEqual(t.methods(), ["GET", "PATCH"])
        # Only the synced Gist's summary is touched.
        self.assertEqual(app.gists[0]["updated_at"], new)
        self.assertEqual(app.gists[1]["updated_at"], other_old)
        # Open detail, prefetched detail cache and cache metadata all advance.
        self.assertEqual(app.current["updated_at"], new)
        self.assertEqual(app._cached_detail(self.gid)["updated_at"], new)
        self.assertEqual(app.load_cache_meta(self.gid)["gist_updated_at"], new)
        # The list renders the new relative time, not the stale one.
        compact = json.dumps(app.build_list_nodes(), ensure_ascii=False)
        self.assertIn(wg._format_gist_relative_time(new), compact)
        self.assertNotIn(wg._format_gist_relative_time(old), compact)
        # The detail page renders the new local timestamp.
        app.view = "detail"
        detail = json.dumps(app.build_detail_nodes(), ensure_ascii=False)
        self.assertIn(wg._format_gist_time(new), detail)
        self.assertNotIn(wg._format_gist_time(old), detail)

    def test_updated_at_refreshes_when_newer_save_queued_during_upload(self) -> None:
        app = self.make_app()
        key, path = self.track(app)
        old = "2026-12-31T10:00:00Z"
        new = "2027-01-01T16:00:00Z"
        app.current["updated_at"] = old
        app.gists = [{"id": self.gid, "description": "notes", "updated_at": old, "files": {}}]
        app.loaded = True
        t = FakeTransport(gid=self.gid, patch_updated_at=new)
        t.get_started = threading.Event()
        t.release_get = threading.Event()
        with mock.patch.object(wg, "github_request_json", side_effect=t):
            path.write_bytes(b"v1")
            app.handle("winc/documentSaved", {"path": str(path)})
            self.assertTrue(t.get_started.wait(5), "worker never started the first GET")
            path.write_bytes(b"v2")
            app.handle("winc/documentSaved", {"path": str(path)})
            t.release_get.set()
            rec = wait_for_sync(app, key, {"synced"})
        self.assertEqual(t.methods(), ["GET", "PATCH", "GET", "PATCH"])
        self.assertEqual(rec["message"], "已同步到 GitHub。")
        self.assertEqual(app.gists[0]["updated_at"], new)
        self.assertEqual(app.current["updated_at"], new)
        self.assertEqual(app.load_cache_meta(self.gid)["gist_updated_at"], new)

    def test_synced_status_is_concise_and_has_no_manual_sync_button(self) -> None:
        app = self.make_app()
        key, _path = self.track(app)
        app.loaded = True
        app.gists = []
        with app._sync_cond:
            rec = app._sync_set_locked(key, self.gid, "notes.md", "synced", "已同步到 GitHub。")
        nodes = app.build_list_nodes()
        compact = json.dumps(nodes, ensure_ascii=False)
        self.assertIn("notes.md · 已同步到 GitHub · ", compact)
        self.assertNotIn("已同步到 GitHub：已同步到 GitHub", compact)
        self.assertNotIn("当前文件：notes.md", compact)
        ids = collect_button_ids(nodes)
        self.assertNotIn("detail:sync", ids)
        self.assertNotIn(f"sync:retry:{rec['sid']}", ids)
        # Detail page uses the same compact status block.
        app.view = "detail"
        app.current = {"id": self.gid, "description": "notes",
                       "files": {"notes.md": {"content": "x"}}}
        detail = app.build_detail_nodes()
        self.assertIn("notes.md · 已同步到 GitHub · ", json.dumps(detail, ensure_ascii=False))
        self.assertNotIn("detail:sync", collect_button_ids(detail))

    def test_discarded_local_edits_are_labelled_restored_not_synced(self) -> None:
        app = self.make_app()
        key, _path = self.track(app)
        app.loaded = True
        app.gists = []
        with app._sync_cond:
            app._sync_set_locked(
                key, self.gid, "notes.md", "synced",
                "已放弃本地修改，本地缓存已恢复为 GitHub 上的版本。"
                "如编辑器仍显示旧内容，请关闭该标签后重新打开。")
        compact = json.dumps(app.build_list_nodes(), ensure_ascii=False)
        self.assertIn("notes.md · 已恢复云端版本 · ", compact)
        self.assertNotIn("已同步到 GitHub", compact)

    def test_error_status_has_exactly_one_retry_button(self) -> None:
        app = self.make_app()
        key, _path = self.track(app)
        app.loaded = True
        app.gists = []
        with app._sync_cond:
            rec = app._sync_set_locked(
                key, self.gid, "notes.md", "error",
                "网络错误。本地修改仍保留，可点「重试同步」。", error_kind="network")
        nodes = app.build_list_nodes()
        ids = collect_button_ids(nodes)
        self.assertEqual(ids.count(f"sync:retry:{rec['sid']}"), 1)
        self.assertNotIn("detail:sync", ids)
        compact = json.dumps(nodes, ensure_ascii=False)
        self.assertIn("notes.md · 同步失败 · ", compact)
        self.assertIn("网络错误。本地修改仍保留", compact)

    def test_list_shows_current_file_status_plus_unresolved_others_only(self) -> None:
        app = self.make_app()
        _key, _path = self.track(app)
        app.loaded = True
        app.gists = []
        other_key = wg.normalize_path(str(app.cache_path("other-gist", "other.md")))
        with app._sync_cond:
            app._sync_set_locked(other_key, "other-gist", "other.md", "synced", "已同步到 GitHub。")
        compact = json.dumps(app.build_list_nodes(), ensure_ascii=False)
        self.assertNotIn("other.md", compact)
        with app._sync_cond:
            app._sync_set_locked(other_key, "other-gist", "other.md", "error", "断网了。",
                                 error_kind="network")
        compact = json.dumps(app.build_list_nodes(), ensure_ascii=False)
        self.assertIn("other.md · 同步失败", compact)


if __name__ == "__main__":
    unittest.main()
