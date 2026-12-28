#!/usr/bin/env python3
"""心跳测试：转写耗时超过租约时，心跳应该续租，任务不该被重复领取。"""
import json, os, sqlite3, subprocess, sys, tempfile, threading, time, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))

MOCK_PORT, SRV_PORT = 8788, 8789
BASE, MOCK = f"http://127.0.0.1:{SRV_PORT}", f"http://127.0.0.1:{MOCK_PORT}"
SLOW = 25.0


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
            time.sleep(SLOW)
            return self._send(200, {"candidates": [{"content": {"parts": [{"text": "慢速转写结果"}]},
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

    tmp = Path(tempfile.mkdtemp(prefix="scribe-hb-"))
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
        # 租约 8 秒，心跳间隔 = 8/3 ≈ 2.7 秒；转写要 25 秒
        cfg = {"gemini": {"api_key": "k", "base_url": MOCK, "model": "gemini-2.5-flash", "api_style": "gemini"},
               "summary": {"api_key": "", "auto": False},
               "lease_seconds": 8, "cancel_check_seconds": 5}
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

        wenv = dict(os.environ, SCRIBE_SERVER=BASE, SCRIBE_WORKER_TOKEN=wtok,
                    GEMINI_API_KEY="k", GEMINI_BASE_URL=MOCK, SCRIBE_POLL_SECONDS="0.2")
        proc = subprocess.Popen([sys.executable, str(REPO / "worker.py"), "--once"], env=wenv,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

        # 观察 20 秒：租约应该一直被续，attempts 应该保持 1
        samples = []
        for i in range(10):
            time.sleep(2)
            row = con.execute("SELECT status, attempts, lease_until, heartbeat FROM jobs WHERE id=?", (jid,)).fetchone()
            samples.append((i * 2 + 2, row[0], row[1], round(row[2] - time.time(), 1)))
        print("采样 (秒, 状态, attempts, 租约剩余):")
        for s in samples:
            print("  ", s)

        out, _ = proc.communicate(timeout=60)
        print(out[-600:])
        code, body, _ = req("GET", f"/api/jobs/{jid}", headers=H)
        job = json.loads(body)
        print("最终:", job["status"], "attempts:", job["attempts"], "transcript:", job["transcript"][:30])

        max_attempts = max(s[2] for s in samples)
        assert max_attempts == 1, f"心跳没续租，任务被重复领取了 {max_attempts} 次"
        assert job["status"] == "transcribed", job
        print("\n心跳续租 OK ✅")
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=5)
        except Exception:
            srv.kill()
        mock.shutdown()


if __name__ == "__main__":
    main()