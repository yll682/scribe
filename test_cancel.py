#!/usr/bin/env python3
"""取消测试：任务被取消后 worker 会中止，且不会把结果写回去。"""
import json, os, sqlite3, subprocess, sys, tempfile, threading, time, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))

MOCK_PORT, SRV_PORT = 8792, 8793
BASE, MOCK = f"http://127.0.0.1:{SRV_PORT}", f"http://127.0.0.1:{MOCK_PORT}"
state = {"gen_calls": 0, "slow": 0.0}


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
            return self._send(200, {}, {"X-Goog-Upload-URL": f"{MOCK}/upload-session/x"})
        if self.path.startswith("/upload-session/"):
            return self._send(200, {"file": {"name": "files/x", "uri": "https://x/files/x", "state": "PROCESSING"}})
        if ":generateContent" in self.path:
            state["gen_calls"] += 1
            if state["slow"]:
                time.sleep(state["slow"])
            return self._send(200, {"candidates": [{"content": {"parts": [{"text": "不该被写回的文字稿"}]},
                                                     "finishReason": "STOP"}]})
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

    tmp = Path(tempfile.mkdtemp(prefix="scribe-cancel-"))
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
        H = {"Cookie": hdrs.get("Set-Cookie").split(";")[0]}
        cfg = {"gemini": {"api_key": "k", "base_url": MOCK, "model": "gemini-2.5-flash", "api_style": "gemini"},
               "summary": {"api_key": "", "auto": False},
               "cancel_check_seconds": 1, "lease_seconds": 30}
        req("POST", "/api/settings", json.dumps(cfg).encode(), {**H, "Content-Type": "application/json"})
        con = sqlite3.connect(tmp / "data" / "scribe.db")
        wtok = json.loads(con.execute("SELECT value FROM settings WHERE key='config'").fetchone()[0])["worker_token"]

        audio = tmp / "a.mp3"
        audio.write_bytes(b"ID3" + b"\x00" * 4000)
        boundary = "----b"
        payload = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.mp3\"\r\n"
                   f"Content-Type: audio/mpeg\r\n\r\n").encode() + audio.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
        code, body, _ = req("POST", "/api/jobs", payload,
                            {**H, "Content-Type": f"multipart/form-data; boundary={boundary}"})
        jid = json.loads(body)["id"]
        print("上传 OK", jid)

        # 让 Gemini 调用变慢，然后在转写中取消
        state["slow"] = 6.0
        wenv = dict(os.environ, SCRIBE_SERVER=BASE, SCRIBE_WORKER_TOKEN=wtok,
                    GEMINI_API_KEY="k", GEMINI_BASE_URL=MOCK, SCRIBE_POLL_SECONDS="0.2")
        proc = subprocess.Popen([sys.executable, str(REPO / "worker.py"), "--once"], env=wenv,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        # 等它进入转写
        for _ in range(60):
            code, body, _ = req("GET", f"/api/jobs/{jid}", headers=H)
            if json.loads(body)["status"] == "transcribing":
                break
            time.sleep(0.2)
        time.sleep(1.0)
        print("转写中，发起取消…")
        code, body, _ = req("POST", f"/api/jobs/{jid}/cancel", headers=H)
        assert code == 200, (code, body)
        assert json.loads(body)["status"] == "cancelled"

        out, _ = proc.communicate(timeout=60)
        print(out[-800:])
        assert "已取消" in out or "取消" in out, out

        code, body, _ = req("GET", f"/api/jobs/{jid}", headers=H)
        job = json.loads(body)
        assert job["status"] == "cancelled", job
        assert not job["transcript"], "取消后不该有文字稿"
        print("取消 OK：状态 cancelled，无文字稿")

        # 取消后 worker 不该再领这个任务
        code, body, _ = req("GET", "/api/worker/next", headers={"X-Worker-Token": wtok})
        assert json.loads(body)["job"] is None, "已取消的任务不该被重新领取"
        print("已取消任务不再被领取 OK")

        # 取消后可以重新排队
        code, body, _ = req("POST", f"/api/jobs/{jid}/retry", headers=H)
        assert code == 200, (code, body)
        code, body, _ = req("GET", f"/api/jobs/{jid}", headers=H)
        assert json.loads(body)["status"] == "uploaded"
        print("取消后可重新排队 OK")

        # 结果接口拒收已取消任务
        req("POST", f"/api/jobs/{jid}/cancel", headers=H)
        code, body, _ = req("POST", f"/api/worker/{jid}/result",
                            json.dumps({"transcript": "x"}).encode(),
                            {"X-Worker-Token": wtok, "Content-Type": "application/json"})
        assert code == 409, (code, body)
        print("已取消任务拒收结果 OK")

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