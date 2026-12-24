"""End-to-end framing smoke test: drive main.py over stdin/stdout like Winc."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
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

    def send(self, message: dict) -> None:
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
                stderr = self.proc.stderr.read().decode("utf-8", "replace") if self.proc.stderr else ""
                raise AssertionError(f"child closed stdout; stderr={stderr!r}")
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
        stderr = self.proc.stderr.read().decode("utf-8", "replace") if self.proc.stderr else ""
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if stream is not None:
                stream.close()
        return self.proc.returncode, stderr


class ProtocolIntegrationTests(unittest.TestCase):
    def test_initialize_then_page_opened_without_token_renders_setup_page(self) -> None:
        child = Child()
        try:
            child.send({"jsonrpc": "2.0", "method": "winc/initialize",
                        "params": {"protocol": 1, "settings": {"apiBase": "https://api.github.com"}}})
            child.send({"jsonrpc": "2.0", "method": "winc/pageOpened",
                        "params": {"page": "wincgists", "tab": 7, "width": 320, "height": 800}})
            request = child.read()
            self.assertEqual(request["method"], "winc/getSecret")
            self.assertEqual(request["params"], {"key": "githubToken"})
            self.assertIn("id", request)
            child.send({"jsonrpc": "2.0", "id": request["id"], "result": {"value": None}})
            render = child.read()
            self.assertEqual(render["method"], "winc/render")
            self.assertEqual(render["params"]["page"], "wincgists")
            text = json.dumps(render["params"]["nodes"], ensure_ascii=False)
            self.assertIn("GitHub Token", text)
            self.assertIn("nav:reload_token", text)
            self.assertIn("nav:oauth_login", text)
            self.assertIn("WincGists", text)
            code, stderr = child.close()
            self.assertEqual(code, 0, stderr)
        finally:
            if child.proc.poll() is None:
                child.proc.kill()
                child.proc.wait(timeout=5)
            for stream in (child.proc.stdin, child.proc.stdout, child.proc.stderr):
                if stream is not None:
                    stream.close()


if __name__ == "__main__":
    unittest.main()
