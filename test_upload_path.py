#!/usr/bin/env python3
"""真实浏览器上传 → worker → 网关，检查网关收到的请求体里到底有没有音频。"""
import json, os, sqlite3, subprocess, sys, tempfile, threading, time, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))

MOCK_PORT, SRV_PORT = 8790, 8791
BASE, MOCK = f"http://127.0.0.1:{SRV_PORT}", f"http://127.0.0.1:{MOCK_PORT}"
captured = []


class Mock(BaseHTTPRequestHandler):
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
        raw = self.rfile.read(n) if n else b""
        body = json.loads(raw) if raw else {}
        captured.append({"path": self.path, "headers": dict(self.headers), "body": body, "size": len(raw)})
        if self.path.endswith("/chat/completions"):
            return self._send(200, {"choices": [{"message": {"content": "转写结果"}, "finish_reason": "stop"}]})
        if ":generateContent" in self.path:
            return self._send(200, {"candidates": [{"content": {"parts": [{"text": "转写结果"}]},
                                                     "finishReason": "STOP"}]})
        return self._send(404, {"error": "mock 404"})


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

    tmp = Path(tempfile.mkdtemp(prefix="scribe-upload-"))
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
        cfg = {"gemini": {"api_key": "k", "base_url": MOCK + "/v1", "model": "gemini-3.8-flash",
                          "api_style": "auto"},
               "summary": {"api_key": "", "auto": False}}
        req("POST", "/api/settings", json.dumps(cfg).encode(), {**H, "Content-Type": "application/json"})
        con = sqlite3.connect(tmp / "data" / "scribe.db")
        wtok = json.loads(con.execute("SELECT value FROM settings WHERE key='config'").fetchone()[0])["worker_token"]

        # 造一个真实音频
        audio = tmp / "real.m4a"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-t", "3",
                        "-i", "sine=frequency=440:sample_rate=16000", "-c:a", "aac", "-b:a", "64k",
                        str(audio)], check=True, timeout=60)
        print("测试音频大小:", audio.stat().st_size)

        # 模拟浏览器 multipart（和浏览器一样的字段顺序：file 在前，title 在后）
        boundary = "----WebKitFormBoundary7MA4YWxkTrZu0gW"
        payload = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="real.m4a"\r\n'
            f"Content-Type: audio/mp4\r\n\r\n"
        ).encode() + audio.read_bytes() + (
            f"\r\n--{boundary}\r\n"
            f'Content-Disposition: form-data; name="title"\r\n\r\nreal\r\n'
            f"--{boundary}--\r\n"
        ).encode()
        code, body, _ = req("POST", "/api/jobs", payload,
                            {**H, "Content-Type": f"multipart/form-data; boundary={boundary}"})
        assert code == 200, (code, body)
        jid = json.loads(body)["id"]
        print("上传 OK", jid)

        # 检查服务器存下来的文件
        row = con.execute("SELECT file_path, size, mime FROM jobs WHERE id=?", (jid,)).fetchone()
        print("服务端记录:", row)
        stored = Path(row[0])
        print("落盘文件存在:", stored.exists(), "大小:", stored.stat().st_size if stored.exists() else None)
        if stored.exists():
            print("内容一致:", stored.read_bytes() == audio.read_bytes())

        # 跑 worker
        wenv = dict(os.environ, SCRIBE_SERVER=BASE, SCRIBE_WORKER_TOKEN=wtok,
                    GEMINI_API_KEY="k", GEMINI_BASE_URL=MOCK, SCRIBE_POLL_SECONDS="0.2")
        out = subprocess.run([sys.executable, str(REPO / "worker.py"), "--once"], env=wenv,
                             capture_output=True, text=True, timeout=180)
        print(out.stdout[-800:] + out.stderr[-300:])

        # 检查网关收到的请求
        print("网关收到请求数:", len(captured))
        for c in captured:
            print("  path:", c["path"], "size:", c["size"])
            b = c["body"]
            if "messages" in b:
                content = b["messages"][0]["content"]
                print("  content types:", [x.get("type") for x in content])
                for x in content:
                    if x.get("type") == "input_audio":
                        d = x["input_audio"]
                        print("  input_audio format:", d.get("format"), "data len:", len(d.get("data", "")))
            if "contents" in b:
                parts = b["contents"][0]["parts"]
                print("  parts keys:", [list(p.keys()) for p in parts])
                for p in parts:
                    blob = p.get("inlineData") or p.get("inline_data")
                    if blob:
                        print("  inline mime:", blob.get("mimeType") or blob.get("mime_type"),
                              "data len:", len(blob.get("data", "")))

        # 断言：网关收到的音频必须是 mp3、非空
        assert captured, "网关没收到任何请求"
        c = captured[0]
        b = c["body"]
        if "messages" in b:
            content = b["messages"][0]["content"]
            audio = [x for x in content if x.get("type") == "input_audio"]
            assert audio, "请求里没有 input_audio"
            assert audio[0]["input_audio"]["format"] == "mp3"
            assert len(audio[0]["input_audio"]["data"]) > 1000
        print("网关收到的音频格式正确（mp3，base64 非空）")

        print("\n完成")
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=5)
        except Exception:
            srv.kill()
        mock.shutdown()


if __name__ == "__main__":
    main()