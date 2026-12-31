"""End-to-end framing smoke test: drive main.py over stdin/stdout like Winc."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAIN = ROOT / "main.py"


class Child:
    def __init__(self) -> None:
        env = os.environ.copy()
        env["WINC_GISTS_CONFIG_DIR"] = tempfile.mkdtemp(prefix="wincgists-proto-")
        for name in ("WINC_GISTS_TOKEN", "GISTPAD_TOKEN", "WINC_GISTS_API_BASE",
                     "GISTPAD_API_BASE", "WINC_GISTS_OAUTH_BASE", "WINC_GISTS_CLIENT_ID"):
            env.pop(name, None)
        self.proc = subprocess.Popen(
            [sys.executable, "-u", str(MAIN)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        self.responses: queue.Queue[dict] = queue.Queue()
        self.outbox_lock = threading.Lock()
        self.reader = threading.Thread(target=self._read_responses, daemon=True)
        self.stderr_text = ""
        self.reader.start()

    def _read_responses(self) -> None:
        try:
            while True:
                self.responses.put(self.read())
        except EOFError:
            return
        except Exception as exc:  # report malformed output without losing diagnostics
            err = self.proc.stderr
            self.stderr_text = err.read().decode("utf-8", "replace") if err is not None else ""
            self.responses.put({"read_error": f"{exc}; stderr={self.stderr_text!r}"})

    def fill(self, message: dict) -> None:
        while True:
            reply = self.responses.get(timeout=5)
            if "read_error" in reply:
                raise AssertionError(reply["read_error"])
            method = reply.get("method")
            if "id" in reply and method:
                params = reply.get("params", {})
                result = {"value": None}
                if method == "winc/getEditor":
                    result = {"path": "sample.py", "text": "line 1\nline 2\n",
                              "selections": [{"start": {"line": 1, "column": 3},
                                              "end": {"line": 1, "column": 6}}]}
                elif method == "winc/showPick":
                    # A single result is sent for both picker layouts; on a host
                    # returning {index}, None simply closes the picker.
                    result = {"index": 0}
                elif method == "winc/showInput":
                    result = {"value": "sample.py"}
                with self.outbox_lock:
                    self.send({"jsonrpc": "2.0", "id": reply["id"], "result": result})
                message.setdefault("requested", []).append(method)
            elif "id" not in reply:
                message.setdefault("notifications", []).append(reply)

    def take(self, method: str, limit: float = 8.0) -> dict:
        while True:
            try:
                reply = self.responses.get(timeout=limit)
            except queue.Empty as exc:
                raise AssertionError(f"no {method} notification from child; stderr={self.stderr_text!r}") from exc
            if "read_error" in reply:
                raise AssertionError(reply["read_error"])
            if reply.get("method") == method:
                return reply

    def send(self, message: dict) -> None:
        with self.outbox_lock:
            body = json.dumps(message, ensure_ascii=False).encode("utf-8")
            assert self.proc.stdin is not None
            self.proc.stdin.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
            self.proc.stdin.flush()

    def read(self) -> dict:
        assert self.proc.stdout is not None
        length = None
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise EOFError("child closed stdout")
            if line in (b"\r\n", b"\n"):
                if length is not None:
                    break
                continue
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":", 1)[1].strip())
        body = self.proc.stdout.read(length)
        return json.loads(body.decode("utf-8"))

    def close(self) -> tuple[int, str]:
        if self.proc.poll() is None:
            try:
                self.send({"jsonrpc": "2.0", "method": "winc/exit", "params": {}})
            except Exception:
                pass
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        self.reader.join(timeout=2)
        if not self.stderr_text and self.proc.stderr:
            self.stderr_text = self.proc.stderr.read().decode("utf-8", "replace")
        stderr = self.stderr_text
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if stream is not None:
                stream.close()
        return self.proc.returncode, stderr


class ProtocolIntegrationTests(unittest.TestCase):
    def test_initialize_then_page_opened_without_token_renders_setup_page(self) -> None:
        child = Child()
        try:
            seen = []
            child.send({"jsonrpc": "2.0", "method": "winc/initialize",
                        "params": {"protocol": 1, "settings": {"apiBase": "https://api.github.com"}}})
            child.send({"jsonrpc": "2.0", "method": "winc/pageOpened",
                        "params": {"page": "wincgists", "tab": 7, "width": 320, "height": 800}})
            messages = []
            request = None
            while request is None:
                msg = child.responses.get(timeout=5)
                if "read_error" in msg:
                    raise AssertionError(msg["read_error"])
                messages.append(msg)
                if msg.get("method") == "winc/getSecret":
                    request = msg
            self.assertEqual(request["method"], "winc/getSecret")
            self.assertEqual(request["params"], {"key": "githubToken"})
            self.assertIn("id", request)
            child.send({"jsonrpc": "2.0", "id": request["id"], "result": {"value": None}})
            render = None
            while render is None:
                msg = child.responses.get(timeout=5)
                if "read_error" in msg:
                    raise AssertionError(msg["read_error"])
                messages.append(msg)
                if msg.get("method") == "winc/render":
                    # Setup status is issued before pageOpened asks for the token.
                    # Waiting for the first render after that request also verifies
                    # that no second render depends on an unanswered getSecret.
                    render = msg
            self.assertEqual(render["method"], "winc/render")
            self.assertEqual(render["params"]["page"], "wincgists")
            text = json.dumps(render["params"]["nodes"], ensure_ascii=False)
            self.assertIn("GitHub Token", text)
            self.assertIn("nav:reload_token", text)
            self.assertIn("nav:oauth_login", text)
            self.assertIn("WincGists", text)
            self.assertIn("winc/setStatus", [m.get("method") for m in messages])
            self.assertIn("winc/setBadge", [m.get("method") for m in messages])
            code, stderr = child.close()
            self.assertEqual(code, 0, stderr)
        finally:
            if child.proc.poll() is None:
                child.close()
            if child.proc.poll() is None:
                child.proc.kill()
                child.proc.wait(timeout=5)
            for stream in (child.proc.stdin, child.proc.stdout, child.proc.stderr):
                if stream is not None:
                    stream.close()

    def test_page_render_over_actual_wire_protocol(self) -> None:
        child = Child()
        try:
            child.send({"jsonrpc": "2.0", "method": "winc/initialize", "params": {
                "protocol": 1, "settings": {"apiBase": "https://api.github.com"}}})
            child.send({"jsonrpc": "2.0", "method": "winc/pageOpened", "params": {
                "page": "wincgists", "tab": 7, "width": 320, "height": 800}})
            request = child.take("winc/getSecret")
            child.send({"jsonrpc": "2.0", "id": request["id"],
                        "result": {"value": None}})
            render = child.take("winc/render")
            self.assertEqual(render["params"]["page"], "wincgists")
            self.assertTrue(render["params"]["nodes"])
            code, stderr = child.close()
            self.assertEqual(code, 0, stderr)
        finally:
            if child.proc.poll() is None:
                child.proc.kill()
                child.proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
