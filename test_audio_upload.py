#!/usr/bin/env python3
"""音频「上传文件」方式（multipart → /audio/transcriptions）测试。

覆盖：
  1. mock /v1/audio/transcriptions 校验 multipart 字节与字段（file/model/prompt/response_format）
  2. Kouri Ai 自动模式先打 /v1/audio/transcriptions（不是 chat/completions）
  3. 上传端点返回 400 → 自动换下一种格式（openai）继续，不整体失败
  4. 纯文本（非 JSON）响应也能当文字稿收下
"""
import json, os, sqlite3, subprocess, sys, tempfile, threading, time, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))

MOCK_PORT, SRV_PORT = 8792, 8793
BASE, MOCK = f"http://127.0.0.1:{SRV_PORT}", f"http://127.0.0.1:{MOCK_PORT}"

seen = []          # 每次请求：{"path", "headers", "fields", "files"}
mode = {"upload": "json"}   # json | text | reject400


def parse_multipart(ctype, raw):
    """极简 multipart 解析：返回 (fields, files)。"""
    boundary = None
    for seg in (ctype or "").split(";"):
        seg = seg.strip()
        if seg.startswith("boundary="):
            boundary = seg[len("boundary="):].strip('"')
    assert boundary, f"Content-Type 里没有 boundary: {ctype!r}"
    fields, files = {}, {}
    for chunk in raw.split(b"--" + boundary.encode())[1:]:
        if chunk.startswith(b"--"):
            break
        chunk = chunk.lstrip(b"\r\n")
        head, sep, data = chunk.partition(b"\r\n\r\n")
        if not sep:
            continue
        if data.endswith(b"\r\n"):
            data = data[:-2]
        name = filename = part_ctype = None
        for line in head.decode("utf-8", "replace").split("\r\n"):
            low = line.lower()
            if low.startswith("content-disposition"):
                for seg in line.split(";"):
                    seg = seg.strip()
                    if seg.startswith("name="):
                        name = seg[len("name="):].strip('"')
                    elif seg.startswith("filename="):
                        filename = seg[len("filename="):].strip('"')
            elif low.startswith("content-type"):
                part_ctype = line.split(":", 1)[1].strip()
        if filename is not None:
            files[name] = {"filename": filename, "content_type": part_ctype, "data": data}
        else:
            fields[name] = data.decode("utf-8", "replace")
    return fields, files


class Mock(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, obj, raw=None):
        body = raw if raw is not None else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json" if raw is None else "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        ctype = self.headers.get("Content-Type") or ""
        rec = {"path": self.path, "headers": dict(self.headers), "fields": {}, "files": {}, "raw_len": len(raw)}
        if ctype.startswith("multipart/form-data"):
            rec["fields"], rec["files"] = parse_multipart(ctype, raw)
        else:
            rec["body"] = json.loads(raw) if raw else {}
        seen.append(rec)

        if self.path.endswith("/audio/transcriptions"):
            if mode["upload"] == "reject400":
                return self._send(400, {"error": {"message": "audio upload not supported"}})
            # 校验 multipart 字段
            assert ctype.startswith("multipart/form-data"), ctype
            assert "file" in rec["files"], list(rec["files"])
            assert rec["fields"].get("model"), rec["fields"]
            assert rec["fields"].get("prompt"), rec["fields"]
            assert rec["fields"].get("response_format") == "json", rec["fields"]
            f = rec["files"]["file"]
            assert f["content_type"] == "audio/mpeg", f["content_type"]
            assert f["filename"].endswith(".mp3"), f["filename"]
            assert len(f["data"]) > 500, len(f["data"])
            if mode["upload"] == "text":
                return self._send(200, None, raw="说话人1：纯文本转写成功。".encode("utf-8"))
            return self._send(200, {"text": "说话人1：上传文件转写成功。", "usage": {"seconds": 1.5}})

        if self.path.endswith("/chat/completions"):
            body = rec["body"]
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
            return self._send(200, {"candidates": [{"content": {"parts": [{"text": "说话人1：内联转写成功。"}]},
                                                     "finishReason": "STOP"}]})

        if self.path.endswith("/messages"):
            return self._send(200, {"content": [{"type": "text", "text": "说话人1：Anthropic 兼容转写成功。"}],
                                    "stop_reason": "end_turn", "usage": {"input_tokens": 10}})

        return self._send(404, {"error": "mock 404 " + self.path})


def req(method, path, data=None, headers=None, timeout=30):
    r = urllib.request.Request(BASE + path, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, resp.read(), resp.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers


def make_mp3(path, seconds=1.5):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-t", str(seconds),
                    "-i", "sine=frequency=440:sample_rate=16000", "-c:a", "libmp3lame",
                    "-b:a", "64k", str(path)], check=True, timeout=60)
    return path


def main():
    mock = ThreadingHTTPServer(("127.0.0.1", MOCK_PORT), Mock)
    threading.Thread(target=mock.serve_forever, daemon=True).start()

    tmp = Path(tempfile.mkdtemp(prefix="scribe-audioup-"))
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

        import providers
        import worker as W

        mp3 = make_mp3(tmp / "a.mp3")
        mp3_bytes = mp3.read_bytes()

        # ---- 0) URL 归一化
        assert providers._openai_audio_upload_url("https://api.kourichat.com/v1/audio/transcriptions") \
            == "https://api.kourichat.com/v1/audio/transcriptions"
        assert providers._openai_audio_upload_url("https://api.kourichat.com/v1/chat/completions") \
            == "https://api.kourichat.com/v1/audio/transcriptions"
        assert providers._openai_audio_upload_url("https://api.kourichat.com/v1") \
            == "https://api.kourichat.com/v1/audio/transcriptions"
        assert providers._openai_audio_upload_url("https://api.kourichat.com") \
            == "https://api.kourichat.com/v1/audio/transcriptions"
        assert providers.endpoint_for("openai-audio", "https://api.kourichat.com/v1", "m") \
            == "https://api.kourichat.com/v1/audio/transcriptions"
        print("URL 归一化 OK")

        # ---- 1) 直接调 providers.openai_audio_upload：校验 multipart 字节与字段
        seen.clear()
        text, meta = providers.openai_audio_upload(MOCK + "/v1", "sk-upload", "gemini-3.8-flash",
                                                   "请把这段音频转写成文字稿。", str(mp3))
        assert "上传文件转写成功" in text, text
        assert meta["model"] == "gemini-3.8-flash", meta
        assert len(seen) == 1, seen
        rec = seen[0]
        assert rec["path"] == "/v1/audio/transcriptions", rec["path"]
        assert rec["headers"].get("Content-Type", "").startswith("multipart/form-data"), rec["headers"]
        assert rec["headers"].get("Authorization") == "Bearer sk-upload", rec["headers"]
        assert rec["files"]["file"]["data"] == mp3_bytes, "上传的 file 字节和本地 mp3 不一致"
        assert rec["fields"]["model"] == "gemini-3.8-flash", rec["fields"]
        assert rec["fields"]["prompt"] == "请把这段音频转写成文字稿。", rec["fields"]
        assert rec["fields"]["response_format"] == "json", rec["fields"]
        print("multipart 字节与字段 OK")

        # ---- 2) Kouri Ai 自动模式：先打 /v1/audio/transcriptions
        assert W.resolve_style({"base_url": "https://api.kourichat.com/v1/audio/transcriptions",
                                "api_style": "auto"}) == "openai-audio"
        cands = W.style_candidates({"base_url": "https://api.kourichat.com/v1", "api_style": "auto"})
        assert cands == ["openai-audio", "openai", "gemini-inline", "anthropic", "gemini"], cands
        cands = W.style_candidates({"base_url": "https://openrouter.ai/api/v1", "api_style": "auto"})
        assert cands[:2] == ["openai", "openai-audio"], cands
        cands = W.style_candidates({"base_url": "https://zenmux.ai/api/v1", "api_style": "auto"})
        assert cands[0] == "gemini-inline" and "openai-audio" in cands, cands
        assert "openai-audio" in W.ALL_STYLES

        # 把 kourichat 的三种协议地址指到 mock 上，跑真实的自动模式
        orig = {k: dict(v) for k, v in W._GATEWAY_BASES.items()}
        for st in ("openai", "openai-audio"):
            W._GATEWAY_BASES["kourichat.com"][st] = MOCK + "/v1"
        W._GATEWAY_BASES["kourichat.com"]["anthropic"] = MOCK + "/anthropic"
        W._GATEWAY_BASES["kourichat.com"]["gemini"] = MOCK
        W._GATEWAY_BASES["kourichat.com"]["gemini-inline"] = MOCK
        try:
            logs = []
            seen.clear()
            cfg = {"base_url": "https://api.kourichat.com/v1", "api_style": "auto"}
            text, meta = W.transcribe_part(mp3, "audio/mpeg", cfg, "sk-kouri", "https://api.kourichat.com/v1",
                                           "gemini-3.8-flash", "转写提示", "openai", 15, 1800, logs.append)
            assert seen, "mock 没收到任何请求"
            assert seen[0]["path"] == "/v1/audio/transcriptions", [s["path"] for s in seen]
            assert meta["style"] == "openai-audio", meta
            assert "上传文件转写成功" in text, text
            assert any("上传音频文件" in m and "/v1/audio/transcriptions" in m for m in logs), logs
            assert not any("sk-kouri" in m for m in logs), logs
            print("Kouri Ai 自动模式先上传文件 OK")

            # ---- 3) 上传端点 400 → 自动换下一种格式（openai）继续
            logs = []
            seen.clear()
            mode["upload"] = "reject400"
            text, meta = W.transcribe_part(mp3, "audio/mpeg", cfg, "sk-kouri", "https://api.kourichat.com/v1",
                                           "gemini-3.8-flash", "转写提示", "openai", 15, 1800, logs.append)
            paths = [s["path"] for s in seen]
            assert paths[0] == "/v1/audio/transcriptions", paths
            assert "/v1/chat/completions" in paths, paths
            assert meta["style"] == "openai", meta
            assert "OpenAI 兼容转写成功" in text, text
            assert any("改用 openai 方式重试" in m for m in logs), logs
            print("400 自动换格式 OK →", meta["style"])
            mode["upload"] = "json"

            # ---- 4) 纯文本响应也能收下
            mode["upload"] = "text"
            logs = []
            seen.clear()
            text, meta = W.transcribe_part(mp3, "audio/mpeg", cfg, "sk-kouri", "https://api.kourichat.com/v1",
                                           "gemini-3.8-flash", "转写提示", "openai-audio", 15, 1800, logs.append)
            assert meta["style"] == "openai-audio", meta
            assert text == "说话人1：纯文本转写成功。", text
            print("纯文本响应 OK")
            mode["upload"] = "json"
        finally:
            W._GATEWAY_BASES.clear()
            W._GATEWAY_BASES.update(orig)

        # ---- 5) 端到端：设置页选 openai-audio → server → worker → mock
        code, body, hdrs = req("POST", "/api/login", json.dumps({"password": "pw"}).encode(),
                               {"Content-Type": "application/json"})
        H = {"Cookie": hdrs.get("Set-Cookie").split(";")[0]}
        con = sqlite3.connect(tmp / "data" / "scribe.db")
        wtok = json.loads(con.execute("SELECT value FROM settings WHERE key='config'").fetchone()[0])["worker_token"]

        boundary = "----b"
        payload = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.mp3\"\r\n"
                   f"Content-Type: audio/mpeg\r\n\r\n").encode() + mp3_bytes + f"\r\n--{boundary}--\r\n".encode()
        code, body, _ = req("POST", "/api/jobs", payload,
                            {**H, "Content-Type": f"multipart/form-data; boundary={boundary}"})
        assert code == 200, (code, body)
        jid = json.loads(body)["id"]

        cfg = {"gemini": {"api_key": "sk-e2e", "base_url": MOCK + "/v1", "model": "gemini-3.8-flash",
                          "api_style": "openai-audio"},
               "summary": {"api_key": "", "auto": False},
               "delete_after_transcribe": False}
        req("POST", "/api/settings", json.dumps(cfg).encode(), {**H, "Content-Type": "application/json"})
        wenv = dict(os.environ, SCRIBE_SERVER=BASE, SCRIBE_WORKER_TOKEN=wtok,
                    GEMINI_API_KEY="", GEMINI_BASE_URL="", SCRIBE_POLL_SECONDS="0.2")
        seen.clear()
        out = subprocess.run([sys.executable, str(REPO / "worker.py"), "--once"], env=wenv,
                             capture_output=True, text=True, timeout=180)
        print(out.stdout[-800:] + out.stderr[-300:])
        assert out.returncode == 0
        code, body, _ = req("GET", f"/api/jobs/{jid}", headers=H)
        job = json.loads(body)
        assert job["status"] == "transcribed", job
        assert "上传文件转写成功" in job["transcript"], job["transcript"]
        assert job["transcript_meta"]["style"] == "openai-audio", job["transcript_meta"]
        assert seen and seen[0]["path"] == "/v1/audio/transcriptions", [s["path"] for s in seen]
        up = seen[0]["files"]["file"]["data"]
        assert up[:3] == b"ID3" or up[:2] in (b"\xff\xfb", b"\xff\xf3"), up[:8]
        print("端到端 openai-audio OK")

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