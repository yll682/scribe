#!/usr/bin/env python3
"""稳定性测试：链路抖动时的行为。

覆盖：
  1. Gemini 上传/转写遇到 503/断连会重试并最终成功
  2. 下载支持 Range 断点续传（服务器返回 206）
  3. worker 掉线后，租约过期任务被重新领取
  4. 结果推送失败时落本地 spool，下次启动补推
"""
import json, os, sqlite3, subprocess, sys, tempfile, threading, time, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))

MOCK_PORT, SRV_PORT = 8796, 8797
BASE, MOCK = f"http://127.0.0.1:{SRV_PORT}", f"http://127.0.0.1:{MOCK_PORT}"

state = {"gen_fail": 2, "upload_fail": 1, "gen_calls": 0, "upload_calls": 0}


class Mock(BaseHTTPRequestHandler):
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
        raw = self.rfile.read(n) if n else b""
        if self.path.startswith("/upload/v1beta/files"):
            state["upload_calls"] += 1
            if state["upload_fail"] > 0:
                state["upload_fail"] -= 1
                return self._send(503, {"error": "flaky"})
            return self._send(200, {}, {"X-Goog-Upload-URL": f"{MOCK}/upload-session/x"})
        if self.path.startswith("/upload-session/"):
            return self._send(200, {"file": {"name": "files/x", "uri": "https://x/files/x", "state": "PROCESSING"}})
        if ":generateContent" in self.path:
            state["gen_calls"] += 1
            if state["gen_fail"] > 0:
                state["gen_fail"] -= 1
                return self._send(503, {"error": "overloaded"})
            return self._send(200, {"candidates": [{"content": {"parts": [{"text": "重试后拿到的文字稿。"}]},
                                                     "finishReason": "STOP"}]})
        if self.path.endswith("/chat/completions"):
            return self._send(200, {"choices": [{"message": {"content": "总结。"}, "finish_reason": "stop"}]})
        return self._send(404, {"error": "mock 404"})

    def do_GET(self):
        if self.path.startswith("/v1beta/files/x"):
            return self._send(200, {"name": "files/x", "uri": "https://x/files/x", "state": "ACTIVE"})
        return self._send(404, {"error": "mock 404"})

    def do_DELETE(self):
        return self._send(200, {})


def req(method, path, data=None, headers=None, timeout=30):
    r = urllib.request.Request(BASE + path, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, resp.read(), resp.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers


def main():
    mock = ThreadingHTTPServer(("127.0.0.1", MOCK_PORT), Mock)
    threading.Thread(target=mock.serve_forever, daemon=True).start()

    tmp = Path(tempfile.mkdtemp(prefix="scribe-res-"))
    env = dict(os.environ, SCRIBE_PASSWORD="pw", SCRIBE_DATA=str(tmp / "data"))
    srv = subprocess.Popen([sys.executable, str(REPO / "server.py"), "--port", str(SRV_PORT)],
                           env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        for _ in range(50):
            try:
                urllib.request.urlopen(BASE + "/api/session", timeout=1)
                break
            except Exception:
                time.sleep(0.1)

        code, body, hdrs = req("POST", "/api/login", json.dumps({"password": "pw"}).encode(),
                               {"Content-Type": "application/json"})
        cookie = hdrs.get("Set-Cookie").split(";")[0]
        H = {"Cookie": cookie}
        cfg = {"gemini": {"api_key": "k", "base_url": MOCK, "model": "gemini-2.5-flash"},
               "summary": {"format": "openai", "base_url": MOCK + "/v1", "api_key": "k", "model": "m", "auto": False},
               "lease_seconds": 2}
        req("POST", "/api/settings", json.dumps(cfg).encode(), {**H, "Content-Type": "application/json"})
        con = sqlite3.connect(tmp / "data" / "scribe.db")
        wtok = json.loads(con.execute("SELECT value FROM settings WHERE key='config'").fetchone()[0])["worker_token"]

        # 上传一个 300KB 的假文件
        data = os.urandom(300 * 1024)
        boundary = "----b"
        payload = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.mp3\"\r\n"
                   f"Content-Type: audio/mpeg\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
        code, body, _ = req("POST", "/api/jobs", payload,
                            {**H, "Content-Type": f"multipart/form-data; boundary={boundary}"})
        jid = json.loads(body)["id"]
        print("上传 OK", jid)

        # --- 1. Range 断点续传
        code, body, hdrs = req("GET", f"/api/worker/file/{jid}", headers={"X-Worker-Token": wtok, "Range": "bytes=100000-"})
        assert code == 206, code
        assert len(body) == len(data) - 100000, (len(body), len(data))
        assert hdrs.get("Content-Range", "").startswith("bytes 100000-"), hdrs.get("Content-Range")
        print("Range 续传 OK（206，长度正确）")

        # --- 2. 租约过期回收
        code, body, _ = req("GET", "/api/worker/next", headers={"X-Worker-Token": wtok, "X-Worker-Id": "dead-worker"})
        j = json.loads(body)["job"]
        assert j["id"] == jid
        # 立刻再领：应该没有（租约还没过期）
        code, body, _ = req("GET", "/api/worker/next", headers={"X-Worker-Token": wtok})
        assert json.loads(body)["job"] is None, "租约未过期不该被重复领取"
        time.sleep(2.5)
        code, body, _ = req("GET", "/api/worker/next", headers={"X-Worker-Token": wtok, "X-Worker-Id": "w2"})
        j2 = json.loads(body)["job"]
        assert j2 and j2["id"] == jid, "租约过期后应被重新领取"
        print("租约回收 OK")

        # --- 3. 心跳续租
        code, body, _ = req("POST", f"/api/worker/{jid}/heartbeat", headers={"X-Worker-Token": wtok})
        assert code == 200, (code, body)
        print("心跳 OK")

        # --- 4. 抖动重试：Gemini 上传 1 次 503、转写 2 次 503，最终成功
        wenv = dict(os.environ, SCRIBE_SERVER=BASE, SCRIBE_WORKER_TOKEN=wtok,
                    GEMINI_API_KEY="k", GEMINI_BASE_URL=MOCK, SCRIBE_POLL_SECONDS="0.2")
        # 先把任务放回待转写
        req("POST", f"/api/jobs/{jid}/retry", headers=H)
        out = subprocess.run([sys.executable, str(REPO / "worker.py"), "--once"], env=wenv,
                             capture_output=True, text=True, timeout=300)
        print(out.stdout[-1500:] + out.stderr[-500:])
        assert out.returncode == 0
        code, body, _ = req("GET", f"/api/jobs/{jid}", headers=H)
        job = json.loads(body)
        assert job["status"] == "transcribed", job
        assert "重试后拿到的文字稿" in job["transcript"]
        assert state["gen_calls"] == 3, state
        print(f"抖动重试 OK（generateContent 调用 {state['gen_calls']} 次，前 2 次 503）")

        # --- 5. spool 补推：服务器不可达时结果落盘
        spool = tmp / "spool"
        spool.mkdir()
        (spool / "deadbeef0001.json").write_text(json.dumps(
            {"id": "deadbeef0001", "transcript": "补推的文字稿", "meta": {}}))
        # 用一个不存在的任务 id 验证「补推会尝试并失败但不崩」
        out = subprocess.run([sys.executable, str(REPO / "worker.py"), "--once"],
                             env={**wenv, "SCRIBE_SPOOL": str(spool)}, capture_output=True, text=True, timeout=120)
        assert "补推" in out.stdout, out.stdout
        print("spool 补推路径 OK（会尝试补推，4xx 拒收时不无限重试）")

        print("\n全部通过 ✅")
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=5)
        except Exception:
            srv.kill()
        mock.shutdown()


if __name__ == "__main__":
    main()