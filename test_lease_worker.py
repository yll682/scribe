#!/usr/bin/env python3
"""worker 侧租约测试：心跳拿到 stale: true 时，worker 应该停手——
不推结果、不报 fail，日志里说明「任务已被重新领取」。

用一个假服务端（记录所有调用）来模拟「任务已经被别人重新领取」。
"""
import json, os, subprocess, sys, tempfile, threading, time, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))

FAKE_PORT, MOCK_PORT = 8780, 8782
FAKE, MOCK = f"http://127.0.0.1:{FAKE_PORT}", f"http://127.0.0.1:{MOCK_PORT}"
SLOW = 12.0

calls = {"heartbeat": [], "log": 0, "result": 0, "fail": 0, "status": 0}
AUDIO = b"ID3" + b"\x00" * 4000


class FakeScribe(BaseHTTPRequestHandler):
    """假服务端：/next 给一个任务，心跳一律回 stale: true。"""

    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, obj, ctype="application/json", raw=None):
        body = raw if raw is not None else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/api/worker/next":
            return self._send(200, {
                "job": {"id": "aaaaaaaaaaaa", "title": "t", "filename": "a.mp3", "mime": "audio/mpeg",
                        "size": len(AUDIO), "file_url": "/api/worker/file/aaaaaaaaaaaa", "attempts": 1},
                "lease_seconds": 6, "cancel_check_seconds": 5,
                "gemini": {"api_key": "k", "model": "gemini-2.5-flash", "base_url": MOCK,
                           "prompt": "转写", "api_style": "gemini", "chunk_seconds": 1800,
                           "split_at_silence": False, "max_inline_mb": 15},
            })
        if p == "/api/worker/file/aaaaaaaaaaaa":
            return self._send(200, None, "audio/mpeg", raw=AUDIO)
        if p.endswith("/status"):
            calls["status"] += 1
            return self._send(200, {"status": "transcribing", "cancelled": False,
                                    "attempts": 2, "worker_id": "other", "lease_seconds": 6, "stale": True})
        if p.endswith("/heartbeat"):
            calls["heartbeat"].append(self.headers.get("X-Worker-Attempt"))
            return self._send(200, {"ok": True, "attempts": 2, "worker_id": "other",
                                    "lease_seconds": 6, "stale": True})
        return self._send(404, {"error": "404"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        p = self.path.split("?")[0]
        if p.endswith("/log"):
            calls["log"] += 1
            return self._send(200, {"ok": True, "added": 1, "attempts": 2, "worker_id": "other",
                                    "lease_seconds": 6, "stale": True})
        if p.endswith("/heartbeat"):
            calls["heartbeat"].append(self.headers.get("X-Worker-Attempt"))
            return self._send(200, {"ok": True, "attempts": 2, "worker_id": "other",
                                    "lease_seconds": 6, "stale": True})
        if p.endswith("/result"):
            calls["result"] += 1
            return self._send(200, {"ok": True})
        if p.endswith("/fail"):
            calls["fail"] += 1
            return self._send(200, {"ok": True})
        return self._send(404, {"error": "404"})


class MockGemini(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, obj, headers=None):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        if self.path.startswith("/upload/v1beta/files"):
            return self._send(200, {}, {"X-Goog-Upload-URL": f"{MOCK}/upload-session/x"})
        if self.path.startswith("/upload-session/"):
            return self._send(200, {"file": {"name": "files/x", "uri": "https://x/files/x", "state": "PROCESSING"}})
        if ":generateContent" in self.path:
            time.sleep(SLOW)
            return self._send(200, {"candidates": [{"content": {"parts": [{"text": "不该被写回的文字稿"}]},
                                                     "finishReason": "STOP"}]})
        return self._send(404, {"error": "mock 404"})

    def do_GET(self):
        if self.path.startswith("/v1beta/files/x"):
            return self._send(200, {"name": "files/x", "uri": "https://x/files/x", "state": "ACTIVE"})
        return self._send(404, {"error": "mock 404"})

    def do_DELETE(self):
        return self._send(200, {})


def main():
    fake = ThreadingHTTPServer(("127.0.0.1", FAKE_PORT), FakeScribe)
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    mock = ThreadingHTTPServer(("127.0.0.1", MOCK_PORT), MockGemini)
    threading.Thread(target=mock.serve_forever, daemon=True).start()

    tmp = Path(tempfile.mkdtemp(prefix="scribe-leasew-"))
    wenv = dict(os.environ, SCRIBE_SERVER=FAKE, SCRIBE_WORKER_TOKEN="t",
                GEMINI_API_KEY="k", GEMINI_BASE_URL=MOCK, SCRIBE_POLL_SECONDS="0.2",
                SCRIBE_WORK_TMP=str(tmp), SCRIBE_SPOOL=str(tmp / "spool"))
    proc = subprocess.Popen([sys.executable, str(REPO / "worker.py"), "--once"], env=wenv,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        out, _ = proc.communicate(timeout=90)
    finally:
        if proc.poll() is None:
            proc.kill()
        fake.shutdown()
        mock.shutdown()

    print(out[-1500:])
    assert calls["heartbeat"], "worker 没发过心跳"
    assert all(a == "1" for a in calls["heartbeat"]), f"心跳没带 attempt：{calls['heartbeat']}"
    assert "任务已被重新领取" in out, out
    assert calls["result"] == 0, f"丢租约后不该推结果（推了 {calls['result']} 次）"
    assert calls["fail"] == 0, f"丢租约后不该报 fail（报了 {calls['fail']} 次）"
    print("心跳次数:", len(calls["heartbeat"]), "attempt:", calls["heartbeat"][:3],
          "result:", calls["result"], "fail:", calls["fail"])
    print("\n丢租约即停 OK ✅")


if __name__ == "__main__":
    main()