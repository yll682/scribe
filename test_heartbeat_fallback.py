#!/usr/bin/env python3
"""心跳健壮性测试：POST 心跳被拒（反代/网关常见）时，
worker 应该「失败重试一次 → 连续 3 次失败后改用 GET」，且失败日志不刷屏。
"""
import json, sys, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))

PORT = 8783
BASE = f"http://127.0.0.1:{PORT}"
calls = {"post": 0, "get": 0}


class Fake(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        if self.path.split("?")[0].endswith("/heartbeat"):
            calls["post"] += 1
            # 模拟「空 body POST 被网关拒掉」：一律 405
            return self._send(405, {"error": "method not allowed"})
        return self._send(404, {"error": "404"})

    def do_GET(self):
        if self.path.split("?")[0].endswith("/heartbeat"):
            calls["get"] += 1
            return self._send(200, {"ok": True, "attempts": 1, "worker_id": "w",
                                    "lease_seconds": 6, "stale": False})
        return self._send(404, {"error": "404"})


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    import worker
    worker.SERVER = BASE
    worker.TOKEN = "t"
    worker.WORKER_ID = "w"
    worker._attempt["value"] = 1

    lines = []
    orig_log = worker.log
    worker.log = lambda msg: (lines.append(msg), orig_log(msg))

    hb = worker.Heartbeat("aaaaaaaaaaaa", interval=0.5, attempt=1)
    hb.start()
    try:
        deadline = time.time() + 25
        while time.time() < deadline and calls["get"] == 0:
            time.sleep(0.2)
        time.sleep(1.0)
    finally:
        hb.stop()
        hb.join(timeout=5)
        worker.log = orig_log
        srv.shutdown()

    print("POST 心跳次数:", calls["post"], " GET 心跳次数:", calls["get"])
    print("心跳日志:")
    for l in lines:
        print("  ", l)

    assert calls["post"] >= 3, f"POST 心跳没重试到 3 次：{calls['post']}"
    assert calls["get"] >= 1, "连续失败 3 次后没有改用 GET 心跳"
    assert hb.use_get, "use_get 没被置上"
    fails = [l for l in lines if "心跳失败" in l]
    assert len(fails) <= 2, f"心跳失败日志刷屏了：{len(fails)} 条"
    assert any("改用 GET 心跳" in l for l in lines), lines
    print("\n心跳失败重试 + GET 回退 OK ✅")


if __name__ == "__main__":
    main()