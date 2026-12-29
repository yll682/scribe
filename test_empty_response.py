#!/usr/bin/env python3
"""空响应测试：服务端 200 但响应体为空 / 不是 JSON 时，worker 必须报错而不是静默返回 {}。

背景（2026-12-29）：用户机器上 worker 连续 4 次领取任务后一条日志都没有。
原因之一是 /api/worker/next 的响应被跨国链路/反代吞成了空 body，
而旧版 `_req()` 写成 `json.loads(body) if body else {}`，静默返回 {}，
main() 看到 job 为 None 就继续睡 5 秒，journalctl 里什么都看不到。
"""
import sys, threading, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))

PORT = 8794
BASE = f"http://127.0.0.1:{PORT}"
mode = {"value": "empty"}


class Fake(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        if mode["value"] == "empty":
            body = b""
        elif mode["value"] == "truncated":
            body = b'{"job": {"id": "abc"'          # 截断的 JSON
        else:
            body = b'{"job": null}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        import worker
        worker.SERVER = BASE
        worker.TOKEN = "t"
        worker.WORKER_ID = "w"
        worker._attempt["value"] = None

        # 1) 空响应 → 必须抛错，且错误信息里带「空响应」
        mode["value"] = "empty"
        try:
            worker._req("GET", "/api/worker/next", timeout=10)
            raise AssertionError("空响应应该抛 RuntimeError，却正常返回了")
        except RuntimeError as e:
            assert "空响应" in str(e), str(e)
            print("1) 空响应 → RuntimeError：", str(e)[:80])

        # 2) 截断的 JSON → 必须抛错，且错误信息里带「不是 JSON」
        mode["value"] = "truncated"
        try:
            worker._req("GET", "/api/worker/next", timeout=10)
            raise AssertionError("截断 JSON 应该抛 RuntimeError，却正常返回了")
        except RuntimeError as e:
            assert "不是 JSON" in str(e), str(e)
            print("2) 截断 JSON → RuntimeError：", str(e)[:80])

        # 3) 正常响应仍然解析
        mode["value"] = "ok"
        d = worker._req("GET", "/api/worker/next", timeout=10)
        assert d == {"job": None}, d
        print("3) 正常 JSON 响应仍能解析 OK")

        # 4) main() 的异常分支：/next 抛错时必须记日志（取任务失败）并继续，不能静默
        import types
        logs = []
        orig_log = worker.log
        orig_req = worker._req
        orig_sleep = worker.time.sleep
        calls = {"n": 0}

        def fake_req(method, path, *a, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("GET /api/worker/next -> 空响应（响应体为空）")
            raise SystemExit(0)   # 第二次直接退出（SystemExit 不会被 except Exception 吞掉）

        import tempfile
        worker.TOKEN = "t"
        worker.SPOOL_DIR = Path(tempfile.mkdtemp(prefix="scribe-empty-spool-"))
        worker.log = lambda msg: logs.append(msg)
        worker._req = fake_req
        worker.time.sleep = lambda s: None
        worker.sys.argv = ["worker.py"]
        try:
            try:
                worker.main()
            except SystemExit:
                pass
        finally:
            worker.log = orig_log
            worker._req = orig_req
            worker.time.sleep = orig_sleep
        assert any("取任务失败" in m and "空响应" in m for m in logs), logs
        print("4) main() 遇到空响应会记「取任务失败：…空响应」并立刻重试 OK")

        print("\n全部通过 ✅")
    finally:
        srv.shutdown()


if __name__ == "__main__":
    main()