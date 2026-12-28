#!/usr/bin/env python3
"""端到端冒烟测试：起一个假的 Gemini + 假的 OpenAI/Anthropic 接口，跑通上传→转写→总结。"""
import json, os, subprocess, sys, tempfile, threading, time, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))

MOCK_PORT = 8798
SRV_PORT = 8799
BASE = f"http://127.0.0.1:{SRV_PORT}"
MOCK = f"http://127.0.0.1:{MOCK_PORT}"

calls = []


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
        calls.append((self.path, dict(self.headers), len(raw)))
        if self.path.startswith("/upload/v1beta/files"):
            # resumable start
            return self._send(200, {}, {"X-Goog-Upload-URL": f"{MOCK}/upload-session/abc"})
        if self.path.startswith("/upload-session/"):
            return self._send(200, {"file": {"name": "files/abc", "uri": "https://x/files/abc", "state": "PROCESSING"}})
        if ":generateContent" in self.path:
            body = json.loads(raw)
            fd = body["contents"][0]["parts"][0].get("fileData") or body["contents"][0]["parts"][0].get("file_data")
            assert (fd.get("fileUri") or fd.get("file_uri")) == "https://x/files/abc"
            return self._send(200, {
                "candidates": [{"content": {"parts": [{"text": "说话人1：这是测试文字稿。\n说话人2：收到。"}]},
                                "finishReason": "STOP"}],
                "usageMetadata": {"totalTokenCount": 123},
            })
        if self.path.endswith("/chat/completions"):
            body = json.loads(raw)
            assert "这是测试文字稿" in body["messages"][-1]["content"]
            return self._send(200, {"choices": [{"message": {"content": "一句话概括：测试。\n要点：1. 收到。"},
                                                  "finish_reason": "stop"}], "usage": {"total_tokens": 50}})
        if self.path.endswith("/messages"):
            body = json.loads(raw)
            assert "这是测试文字稿" in body["messages"][-1]["content"]
            return self._send(200, {"content": [{"type": "text", "text": "Anthropic 总结：测试。"}],
                                    "stop_reason": "end_turn", "usage": {"input_tokens": 10}})
        return self._send(404, {"error": "mock 404 " + self.path})

    def do_GET(self):
        if self.path.startswith("/v1beta/files/abc"):
            return self._send(200, {"name": "files/abc", "uri": "https://x/files/abc", "state": "ACTIVE"})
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

    tmp = Path(tempfile.mkdtemp(prefix="scribe-test-"))
    env = dict(os.environ, SCRIBE_PASSWORD="testpw", SCRIBE_DATA=str(tmp / "data"))
    srv = subprocess.Popen([sys.executable, str(REPO / "server.py"), "--port", str(SRV_PORT)],
                           env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        for _ in range(50):
            try:
                urllib.request.urlopen(BASE + "/api/session", timeout=1)
                break
            except Exception:
                time.sleep(0.1)
        else:
            raise SystemExit("server 没起来")

        # 1. 未登录访问被拒
        code, _, _ = req("GET", "/api/jobs")
        assert code == 401, code

        # 2. 登录
        code, body, hdrs = req("POST", "/api/login", json.dumps({"password": "testpw"}).encode(),
                               {"Content-Type": "application/json"})
        assert code == 200, (code, body)
        cookie = hdrs.get("Set-Cookie").split(";")[0]
        H = {"Cookie": cookie}

        # 3. 写配置
        cfg = {
            "gemini": {"api_key": "fake-gemini-key", "base_url": MOCK, "model": "gemini-2.5-flash",
                       "api_style": "gemini"},
            "summary": {"format": "openai", "base_url": MOCK + "/v1", "api_key": "fake", "model": "m",
                        "auto": True},
        }
        code, body, _ = req("POST", "/api/settings", json.dumps(cfg).encode(),
                            {**H, "Content-Type": "application/json"})
        assert code == 200, (code, body)
        s = json.loads(body)
        assert s["gemini"]["api_key"].startswith("••••"), s["gemini"]
        assert s["summary"]["api_key"].startswith("••••")
        worker_token = s["worker_token"]  # 掩码了，需要从数据库拿真值
        import sqlite3
        con = sqlite3.connect(tmp / "data" / "scribe.db")
        worker_token = json.loads(con.execute("SELECT value FROM settings WHERE key='config'").fetchone()[0])["worker_token"]
        print("配置 OK, worker_token 长度", len(worker_token))

        # 4. 上传一个假音频（multipart 手工拼）
        audio = tmp / "测试音频.mp3"
        audio.write_bytes(b"ID3" + b"\x00" * 5000)
        boundary = "----scribeBoundary123"
        parts = []
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"title\"\r\n\r\n我的测试\r\n".encode())
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"测试音频.mp3\"\r\n"
            f"Content-Type: audio/mpeg\r\n\r\n".encode() + audio.read_bytes() + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        payload = b"".join(parts)
        code, body, _ = req("POST", "/api/jobs", payload,
                            {**H, "Content-Type": f"multipart/form-data; boundary={boundary}"})
        assert code == 200, (code, body)
        jid = json.loads(body)["id"]
        print("上传 OK, job", jid)

        # 5. 跑 worker --once
        wenv = dict(os.environ, SCRIBE_SERVER=BASE, SCRIBE_WORKER_TOKEN=worker_token,
                    GEMINI_API_KEY="fake-gemini-key", GEMINI_BASE_URL=MOCK)
        out = subprocess.run([sys.executable, str(REPO / "worker.py"), "--once"], env=wenv,
                             capture_output=True, text=True, timeout=120)
        print("worker 输出:\n" + out.stdout + out.stderr)
        assert out.returncode == 0, out.returncode

        # 5b. 实时日志：worker 应该把过程日志推上来了
        code, body, _ = req("GET", f"/api/jobs/{jid}/logs", headers=H)
        logs = json.loads(body)["logs"]
        msgs = [l["msg"] for l in logs]
        print("日志条数:", len(logs), "| 示例:", msgs[:4])
        assert len(logs) >= 3, logs
        assert any("下载" in m for m in msgs), msgs
        assert any("转写" in m for m in msgs), msgs
        # 增量拉取：after 之后只返回新条目
        code, body, _ = req("GET", f"/api/jobs/{jid}/logs?after={logs[-1]['id']}", headers=H)
        assert json.loads(body)["logs"] == [], "after 之后不该有新日志"

        # 6. 检查结果
        code, body, _ = req("GET", f"/api/jobs/{jid}", headers=H)
        job = json.loads(body)
        assert job["status"] == "done", job
        assert "这是测试文字稿" in job["transcript"]
        assert "一句话概括" in job["summary"]
        assert job["file_deleted"] is True, "原始文件应已删除"
        print("转写+总结 OK:", job["status"])

        # 7. Anthropic 格式总结
        code, body, _ = req("POST", f"/api/jobs/{jid}/summarize",
                            json.dumps({"format": "anthropic", "base_url": MOCK, "model": "claude-x"}).encode(),
                            {**H, "Content-Type": "application/json"})
        assert code == 200, (code, body)
        assert "Anthropic 总结" in json.loads(body)["summary"]
        print("Anthropic 总结 OK")

        # 8. 导出
        code, body, _ = req("GET", f"/api/jobs/{jid}/export", headers=H)
        assert code == 200 and "文字稿" in body.decode() and "总结" in body.decode()
        print("导出 OK")

        # 9. 删除
        code, body, _ = req("DELETE", f"/api/jobs/{jid}", headers=H)
        assert code == 200
        code, _, _ = req("GET", f"/api/jobs/{jid}", headers=H)
        assert code == 404
        print("删除 OK")

        # 10. 粘贴文字稿
        code, body, _ = req("POST", "/api/jobs/text",
                            json.dumps({"text": "这是测试文字稿，粘贴进来的。", "summarize": False}).encode(),
                            {**H, "Content-Type": "application/json"})
        assert code == 200, (code, body)
        print("粘贴文字稿 OK")

        # 11. 本地文件模式：只推文字稿，不上传原文件
        local_audio = tmp / "本地音频.m4a"
        local_audio.write_bytes(b"\x00" * 2048)
        out = subprocess.run([sys.executable, str(REPO / "worker.py"), str(local_audio), "--title", "本地测试"],
                             env=wenv, capture_output=True, text=True, timeout=120)
        print("local 模式输出:\n" + out.stdout + out.stderr)
        assert out.returncode == 0, out.returncode
        code, body, _ = req("GET", "/api/jobs", headers=H)
        jobs = json.loads(body)["jobs"]
        hit = [j for j in jobs if j["title"] == "本地测试"]
        assert hit, jobs
        code, body, _ = req("GET", f"/api/jobs/{hit[0]['id']}", headers=H)
        lj = json.loads(body)
        assert lj["status"] == "done" and "这是测试文字稿" in lj["transcript"], lj
        assert lj["file_deleted"] is True
        print("本地文件模式 OK")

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