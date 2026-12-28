#!/usr/bin/env python3
"""第三方 Gemini 兼容平台测试：OpenAI 兼容 / Gemini 内联 两种方式。"""
import json, os, sqlite3, subprocess, sys, tempfile, threading, time, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))

MOCK_PORT, SRV_PORT = 8794, 8795
BASE, MOCK = f"http://127.0.0.1:{SRV_PORT}", f"http://127.0.0.1:{MOCK_PORT}"
seen = []
reject_openai = False
drop_audio_openai = False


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
        seen.append((self.path, body))

        if self.path.endswith("/messages"):
            content = body["messages"][0]["content"]
            if isinstance(content, str):
                return self._send(200, {"content": [{"type": "text", "text": "Anthropic 格式总结成功。"}],
                                        "stop_reason": "end_turn", "usage": {"input_tokens": 10}})
            audio = [c for c in content if c.get("type") == "audio"]
            assert audio, [c.get("type") for c in content]
            src = audio[0]["source"]
            assert src["type"] == "base64" and src["media_type"].startswith("audio/"), src
            assert len(src["data"]) > 100
            return self._send(200, {"content": [{"type": "text", "text": "说话人1：Anthropic 兼容转写成功。"}],
                                    "stop_reason": "end_turn", "usage": {"input_tokens": 10}})

        if self.path.endswith("/chat/completions"):
            if reject_openai:
                return self._send(400, {"error": "input_audio not supported"})
            if drop_audio_openai:
                # 模拟网关把音频丢掉：模型只看到文字，回一句「没收到音频」
                return self._send(200, {"choices": [{"message": {"content":
                    "没有检测到你上传或附带的音视频文件。\n\n请直接发送需要转写的音视频文件，收到后我马上转写。"},
                    "finish_reason": "stop"}]})
            content = body["messages"][0]["content"]
            kinds = [c.get("type") for c in content]
            assert "input_audio" in kinds, kinds
            audio = [c for c in content if c.get("type") == "input_audio"][0]["input_audio"]
            assert audio["format"] == "mp3", audio["format"]
            assert len(audio["data"]) > 100
            return self._send(200, {"choices": [{"message": {"content": "说话人1：OpenAI 兼容转写成功。"},
                                                 "finish_reason": "stop"}],
                                    "usage": {"total_tokens": 42}})

        if ":generateContent" in self.path:
            parts = body["contents"][0]["parts"]
            inline = [p for p in parts if "inlineData" in p or "inline_data" in p]
            if not inline:
                # 总结请求（纯文本）
                return self._send(200, {"candidates": [{"content": {"parts": [{"text": "Gemini 格式总结成功。"}]},
                                                         "finishReason": "STOP"}]})
            blob = inline[0].get("inlineData") or inline[0].get("inline_data")
            assert len(blob["data"]) > 100
            # 第三方端点不该收到 thinkingConfig
            assert "thinkingConfig" not in body.get("generationConfig", {}), body["generationConfig"]
            return self._send(200, {"candidates": [{"content": {"parts": [{"text": "说话人1：内联转写成功。"}]},
                                                     "finishReason": "STOP"}]})

        return self._send(404, {"error": "mock 404 " + self.path})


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

    tmp = Path(tempfile.mkdtemp(prefix="scribe-third-"))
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
        con = sqlite3.connect(tmp / "data" / "scribe.db")
        wtok = json.loads(con.execute("SELECT value FROM settings WHERE key='config'").fetchone()[0])["worker_token"]

        # 造一个真的可解码音频
        audio = tmp / "a.mp3"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-t", "1.5",
                        "-i", "sine=frequency=440:sample_rate=16000", "-c:a", "libmp3lame",
                        "-b:a", "64k", str(audio)], check=True, timeout=60)
        boundary = "----b"
        payload = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.mp3\"\r\n"
                   f"Content-Type: audio/mpeg\r\n\r\n").encode() + audio.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
        code, body, _ = req("POST", "/api/jobs", payload,
                            {**H, "Content-Type": f"multipart/form-data; boundary={boundary}"})
        jid = json.loads(body)["id"]

        # ---- 1) OpenAI 兼容（Zenmux / OpenRouter / Kouri Chat 这类）
        cfg = {"gemini": {"api_key": "sk-third", "base_url": MOCK + "/v1", "model": "gemini-3.8-flash",
                          "api_style": "auto"},
               "summary": {"api_key": "", "auto": False},
               "delete_after_transcribe": False}
        req("POST", "/api/settings", json.dumps(cfg).encode(), {**H, "Content-Type": "application/json"})
        wenv = dict(os.environ, SCRIBE_SERVER=BASE, SCRIBE_WORKER_TOKEN=wtok,
                    GEMINI_API_KEY="", GEMINI_BASE_URL="", SCRIBE_POLL_SECONDS="0.2")
        out = subprocess.run([sys.executable, str(REPO / "worker.py"), "--once"], env=wenv,
                             capture_output=True, text=True, timeout=180)
        print(out.stdout[-800:] + out.stderr[-300:])
        assert out.returncode == 0
        code, body, _ = req("GET", f"/api/jobs/{jid}", headers=H)
        job = json.loads(body)
        assert job["status"] == "transcribed", job
        assert "OpenAI 兼容转写成功" in job["transcript"], job["transcript"]
        assert job["transcript_meta"]["style"] == "openai", job["transcript_meta"]
        print("OpenAI 兼容方式 OK")

        # ---- 2) Gemini 内联（第三方 Gemini 兼容端点，无 Files API）
        seen.clear()
        req("POST", f"/api/jobs/{jid}/retry", headers=H)
        cfg["gemini"]["base_url"] = MOCK
        cfg["gemini"]["api_style"] = "gemini-inline"
        req("POST", "/api/settings", json.dumps(cfg).encode(), {**H, "Content-Type": "application/json"})
        out = subprocess.run([sys.executable, str(REPO / "worker.py"), "--once"], env=wenv,
                             capture_output=True, text=True, timeout=180)
        print(out.stdout[-800:] + out.stderr[-300:])
        assert out.returncode == 0
        code, body, _ = req("GET", f"/api/jobs/{jid}", headers=H)
        job = json.loads(body)
        assert job["status"] == "transcribed", job
        assert "内联转写成功" in job["transcript"], job["transcript"]
        assert job["transcript_meta"]["style"] == "gemini-inline"
        print("Gemini 内联方式 OK")

        # ---- 2b) Anthropic 兼容
        seen.clear()
        req("POST", f"/api/jobs/{jid}/retry", headers=H)
        cfg["gemini"]["base_url"] = MOCK + "/anthropic"
        cfg["gemini"]["api_style"] = "auto"
        req("POST", "/api/settings", json.dumps(cfg).encode(), {**H, "Content-Type": "application/json"})
        out = subprocess.run([sys.executable, str(REPO / "worker.py"), "--once"], env=wenv,
                             capture_output=True, text=True, timeout=180)
        print(out.stdout[-600:] + out.stderr[-200:])
        assert out.returncode == 0
        code, body, _ = req("GET", f"/api/jobs/{jid}", headers=H)
        job = json.loads(body)
        assert job["status"] == "transcribed", job
        assert "Anthropic 兼容转写成功" in job["transcript"], job["transcript"]
        assert job["transcript_meta"]["style"] == "anthropic"
        print("Anthropic 兼容方式 OK")

        # ---- 2c) 自动回退：首选 openai 返回 400，自动换 gemini-inline
        seen.clear()
        req("POST", f"/api/jobs/{jid}/retry", headers=H)
        cfg["gemini"]["base_url"] = MOCK + "/v1"
        cfg["gemini"]["api_style"] = "auto"
        req("POST", "/api/settings", json.dumps(cfg).encode(), {**H, "Content-Type": "application/json"})
        # 让 mock 对 chat/completions 返回 400
        globals()["reject_openai"] = True
        out = subprocess.run([sys.executable, str(REPO / "worker.py"), "--once"], env=wenv,
                             capture_output=True, text=True, timeout=180)
        print(out.stdout[-700:] + out.stderr[-200:])
        assert out.returncode == 0
        code, body, _ = req("GET", f"/api/jobs/{jid}", headers=H)
        job = json.loads(body)
        assert job["status"] == "transcribed", job
        assert job["transcript_meta"]["style"] in ("gemini-inline", "anthropic", "gemini"), job["transcript_meta"]
        print("格式自动回退 OK →", job["transcript_meta"]["style"])
        globals()["reject_openai"] = False

        # ---- 2d) 总结：Gemini 原生格式
        req("POST", f"/api/jobs/{jid}/retry", headers=H)
        cfg["gemini"]["base_url"] = MOCK
        cfg["gemini"]["api_style"] = "gemini-inline"
        cfg["summary"] = {"format": "gemini", "base_url": MOCK, "api_key": "k", "model": "gemini-3.8-flash",
                          "auto": False}
        req("POST", "/api/settings", json.dumps(cfg).encode(), {**H, "Content-Type": "application/json"})
        out = subprocess.run([sys.executable, str(REPO / "worker.py"), "--once"], env=wenv,
                             capture_output=True, text=True, timeout=180)
        assert out.returncode == 0
        code, body, _ = req("POST", f"/api/jobs/{jid}/summarize", b"{}",
                            {**H, "Content-Type": "application/json"})
        assert code == 200, (code, body)
        assert "Gemini 格式总结成功" in json.loads(body)["summary"], body
        print("总结 Gemini 格式 OK")

        # ---- 2e) 总结：自动格式 + 被拒后回退
        cfg["summary"] = {"format": "auto", "base_url": MOCK + "/v1", "api_key": "k",
                          "model": "gemini-3.8-flash", "auto": False}
        req("POST", "/api/settings", json.dumps(cfg).encode(), {**H, "Content-Type": "application/json"})
        globals()["reject_openai"] = True
        code, body, _ = req("POST", f"/api/jobs/{jid}/summarize", b"{}",
                            {**H, "Content-Type": "application/json"})
        globals()["reject_openai"] = False
        assert code == 200, (code, body)
        assert "总结成功" in json.loads(body)["summary"], body
        print("总结自动回退 OK")

        # ---- 2f) 网关把音频丢掉（模型回「没收到音频」）→ 不能当文字稿收下，要换格式重试
        req("POST", f"/api/jobs/{jid}/retry", headers=H)
        cfg["gemini"]["base_url"] = MOCK + "/v1"
        cfg["gemini"]["api_style"] = "auto"
        cfg["summary"] = {"api_key": "", "auto": False}
        req("POST", "/api/settings", json.dumps(cfg).encode(), {**H, "Content-Type": "application/json"})
        globals()["drop_audio_openai"] = True
        out = subprocess.run([sys.executable, str(REPO / "worker.py"), "--once"], env=wenv,
                             capture_output=True, text=True, timeout=180)
        globals()["drop_audio_openai"] = False
        print(out.stdout[-900:] + out.stderr[-200:])
        assert out.returncode == 0
        code, body, _ = req("GET", f"/api/jobs/{jid}", headers=H)
        job = json.loads(body)
        assert job["status"] == "transcribed", job
        assert "没收到音频" not in job["transcript"], job["transcript"]
        assert job["transcript_meta"]["style"] != "openai", job["transcript_meta"]
        print("丢音频检测 + 自动换格式 OK →", job["transcript_meta"]["style"])

        # ---- 3) 自动识别：第三方地址 + 非 /v1 结尾 → gemini-inline
        import importlib
        sys.path.insert(0, str(REPO))
        import worker as W
        assert W.resolve_style({"base_url": "", "api_style": "auto"}) == "gemini"
        assert W.resolve_style({"base_url": "https://generativelanguage.googleapis.com", "api_style": "auto"}) == "gemini"
        assert W.resolve_style({"base_url": "https://zenmux.ai/api/v1", "api_style": "auto"}) == "openai"
        assert W.resolve_style({"base_url": "https://openrouter.ai/api/v1", "api_style": "auto"}) == "openai"
        assert W.resolve_style({"base_url": "https://kouri.example.com", "api_style": "auto"}) == "gemini-inline"
        assert W.resolve_style({"base_url": "https://zenmux.ai/api/anthropic", "api_style": "auto"}) == "anthropic"
        assert W.resolve_style({"base_url": "https://openrouter.ai/api/v1/messages", "api_style": "auto"}) == "anthropic"
        cands = W.style_candidates({"base_url": "https://zenmux.ai/api/v1", "api_style": "auto"})
        assert cands[0] == "openai" and set(cands) == {"openai", "gemini-inline", "anthropic", "gemini"}, cands
        assert W.style_candidates({"base_url": "https://zenmux.ai/api/v1", "api_style": "openai"}) == ["openai"]
        print("自动识别 OK")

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