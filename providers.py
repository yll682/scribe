#!/usr/bin/env python3
"""外部模型接口：Gemini（转写）、OpenAI 兼容 / Anthropic 兼容（总结）。

只用标准库。所有请求走 urllib，自动尊重 http_proxy / https_proxy 环境变量。
所有调用都带重试（指数退避 + 抖动 + Retry-After），因为国内到境外链路经常抖动。
"""
from __future__ import annotations

import json
import os
import http.client
import random
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid

GEMINI_BASE = os.environ.get("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com").rstrip("/")

# 这些状态码值得重试：限流、超时、网关/上游临时故障
RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 520, 521, 522, 524, 529}


class Cancelled(RuntimeError):
    """任务被用户取消，立刻中止（不重试）。"""


_cancel_check = None
_active_lock = threading.Lock()
_active_responses = set()
_active_sockets = set()


def _track(resp):
    with _active_lock:
        _active_responses.add(resp)


def _untrack(resp):
    with _active_lock:
        _active_responses.discard(resp)


class _TrackedHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        super().connect()
        with _active_lock:
            _active_sockets.add(self.sock)


class _TrackedHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        super().connect()
        with _active_lock:
            _active_sockets.add(self.sock)


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_TrackedHTTPConnection, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_TrackedHTTPSConnection, req, context=self._context)


def abort_active():
    """取消时调用：shutdown 所有在途 socket，让阻塞的 connect/read 立刻抛错返回。"""
    with _active_lock:
        socks = list(_active_sockets)
        _active_sockets.clear()
        resps = list(_active_responses)
        _active_responses.clear()
    for sock in socks:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except Exception:  # noqa: BLE001
            pass
        try:
            sock.close()
        except Exception:  # noqa: BLE001
            pass
    for r in resps:
        try:
            r.close()
        except Exception:  # noqa: BLE001
            pass


def set_cancel_check(fn):
    """worker 注册一个「是否已取消」的回调；retry 的等待期间也会检查。"""
    global _cancel_check
    _cancel_check = fn


def check_cancel():
    if _cancel_check and _cancel_check():
        raise Cancelled("任务已取消")


# 模型/网关把音频丢掉时，模型会回一句「没有检测到音频文件」之类的话。
# 这种回复不能当文字稿收下，要当成失败（不可重试，让上层换一种格式重试）。
class ProviderError(RuntimeError):
    def __init__(self, msg, status=None, retryable=False, retry_after=None):
        super().__init__(msg)
        self.status = status
        self.retryable = retryable
        self.retry_after = retry_after


# ---------------------------------------------------------------- 基础请求


def _open(method, url, headers=None, body=None, timeout=60):
    req = urllib.request.Request(url, data=body, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    # 带 socket 跟踪的 opener：取消时能 shutdown 在途连接
    opener = urllib.request.build_opener(_HTTPHandler, _HTTPSHandler)
    try:
        resp = opener.open(req, timeout=timeout)
        _track(resp)
        return resp
    except urllib.error.HTTPError as e:
        try:
            detail = e.read(4000).decode("utf-8", "replace")
        except Exception:
            detail = ""
        ra = None
        try:
            ra = float(e.headers.get("Retry-After")) if e.headers and e.headers.get("Retry-After") else None
        except (TypeError, ValueError):
            ra = None
        raise ProviderError(
            f"HTTP {e.code} {url.split('?')[0]}: {detail}",
            status=e.code, retryable=e.code in RETRY_STATUS, retry_after=ra,
        ) from None
    except urllib.error.URLError as e:
        raise ProviderError(f"连接失败 {url.split('?')[0]}: {e.reason}", retryable=True) from None
    except (TimeoutError, OSError) as e:
        raise ProviderError(f"网络错误 {url.split('?')[0]}: {e}", retryable=True) from None


def _json(resp):
    try:
        raw = resp.read()
    except (OSError, ValueError) as e:
        raise ProviderError(f"连接被中止: {e}", retryable=True) from None
    finally:
        _untrack(resp)
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        # 200 但 body 被截断（连接中途断）也会走到这里，值得重试
        raise ProviderError(f"返回不是 JSON: {raw[:500]!r}", retryable=True) from None


# 400 里出现这些词，说明是「某个参数不被接受」，可以去掉该参数重试
_PARAM_HINTS = ("max_tokens", "max_output_tokens", "max_completion_tokens", "maxoutputtokens",
                "temperature", "stream", "top_p", "top_k", "thinkingconfig", "thinking_config")


def _post_json_tokens(url, payload, headers=None, timeout=120, log=None):
    """发请求；遇到「参数不被接受」的 400 时，去掉/调小该参数重试（最多 3 次）。

    网关对可选参数的容忍度差别很大：max_tokens 超过模型上限、reasoning 模型不接受
    temperature、某些网关不接受 stream=false 等，都会直接 400。
    """
    body = json.loads(json.dumps(payload))
    for attempt in range(4):
        try:
            return _post_json(url, body, headers, timeout)
        except ProviderError as e:
            if e.status != 400 or attempt == 3:
                raise
            msg = str(e).lower()
            changed = False
            if "max_tokens" in msg or "max_output_tokens" in msg or "max_completion_tokens" in msg \
                    or "maxoutputtokens" in msg:
                if "max_tokens" in body and body["max_tokens"] > 8192:
                    body["max_tokens"] = 8192
                    changed = True
                gc = body.get("generationConfig")
                if isinstance(gc, dict) and gc.get("maxOutputTokens", 0) > 8192:
                    gc["maxOutputTokens"] = 8192
                    changed = True
                if log and changed:
                    log("  max_tokens 被拒（可能超过模型上限），降到 8192 重试")
            if not changed and "temperature" in msg and "temperature" in body:
                body.pop("temperature", None)
                changed = True
                if log:
                    log("  temperature 被拒，去掉后重试")
            if not changed and "stream" in msg and "stream" in body:
                body.pop("stream", None)
                changed = True
                if log:
                    log("  stream 被拒，去掉后重试")
            if not changed:
                # 兜底：去掉所有可选参数再试一次
                for k in ("temperature", "stream", "top_p", "top_k"):
                    if k in body:
                        body.pop(k, None)
                        changed = True
                gc = body.get("generationConfig")
                if isinstance(gc, dict):
                    for k in ("temperature", "topP", "topK", "thinkingConfig"):
                        if k in gc:
                            gc.pop(k, None)
                            changed = True
                if log and changed:
                    log("  请求被拒，去掉可选参数后重试")
            if not changed:
                raise


def _post_json(url, payload, headers=None, timeout=120):
    h = {"Content-Type": "application/json"}
    h.update(headers or {})
    resp = _open("POST", url, h, json.dumps(payload).encode("utf-8"), timeout)
    try:
        with resp:
            return _json(resp)
    finally:
        _untrack(resp)


def retry(fn, attempts=5, base=2.0, cap=60.0, label="", log=None):
    """对可重试的 ProviderError 做指数退避重试。"""
    last = None
    for i in range(attempts):
        check_cancel()
        try:
            return fn()
        except ProviderError as e:
            last = e
            if not e.retryable or i == attempts - 1:
                raise
            wait = min(cap, base * (2 ** i)) * (0.7 + random.random() * 0.6)
            if e.retry_after:
                wait = max(wait, min(e.retry_after, cap))
            if log:
                log(f"{label} 第 {i + 1} 次失败（{e}），{wait:.1f}s 后重试")
            # 等待期间也要能立刻响应取消
            end = time.time() + wait
            while time.time() < end:
                check_cancel()
                time.sleep(min(0.5, max(0.0, end - time.time())))
    raise last


# ---------------------------------------------------------------- Gemini


def _upload_start(base, api_key, size, mime, display_name, timeout=60):
    headers = {
        "X-Goog-Upload-Protocol": "resumable",
        "X-Goog-Upload-Command": "start",
        "X-Goog-Upload-Header-Content-Length": str(size),
        "X-Goog-Upload-Header-Content-Type": mime,
        "Content-Type": "application/json",
    }
    body = json.dumps({"file": {"display_name": display_name}}).encode("utf-8")
    resp = _open("POST", f"{base}/upload/v1beta/files?key={api_key}", headers, body, timeout)
    with resp:
        url = resp.headers.get("X-Goog-Upload-URL") or resp.headers.get("x-goog-upload-url")
        resp.read()
    if not url:
        raise ProviderError("Files API 没有返回 X-Goog-Upload-URL", retryable=True)
    return url


def _upload_offset(upload_url, timeout=60):
    """查询 resumable 上传已提交的字节数。"""
    resp = _open("POST", upload_url,
                 {"X-Goog-Upload-Command": "query", "Content-Length": "0"}, b"", timeout)
    with resp:
        got = resp.headers.get("X-Goog-Upload-Size-Received") or resp.headers.get("x-goog-upload-size-received")
        resp.read()
    try:
        return int(got or 0)
    except ValueError:
        return 0


def gemini_upload(path, mime, api_key, display_name, base=None, timeout=1800, log=None):
    """Files API resumable 上传，断线后从已提交的 offset 续传。返回 file 对象。"""
    base = (base or GEMINI_BASE).rstrip("/")
    size = os.path.getsize(path)
    state = {"url": None, "started": False}

    def attempt():
        if not state["url"]:
            state["url"] = _upload_start(base, api_key, size, mime, display_name)
        offset = 0
        if state["started"]:
            try:
                offset = _upload_offset(state["url"])
            except ProviderError:
                offset = 0
            if offset > size:
                offset = 0
        state["started"] = True
        with open(path, "rb") as f:
            f.seek(offset)
            headers = {
                "X-Goog-Upload-Command": "upload, finalize",
                "X-Goog-Upload-Offset": str(offset),
                "Content-Length": str(size - offset),
                "Content-Type": mime,
            }
            resp = _open("POST", state["url"], headers, f, timeout=timeout)
            with resp:
                data = _json(resp)
        info = data.get("file") or {}
        if not info.get("name"):
            raise ProviderError(f"上传返回异常: {json.dumps(data)[:500]}", retryable=True)
        return info

    return retry(attempt, attempts=6, base=3.0, label="Gemini 上传", log=log)


def _get_file(name, api_key, base, timeout=60):
    resp = _open("GET", f"{base}/v1beta/{name}?key={api_key}", timeout=timeout)
    with resp:
        return _json(resp)


def gemini_wait_active(name, api_key, base=None, timeout=900, interval=2.0, log=None):
    base = (base or GEMINI_BASE).rstrip("/")
    deadline = time.time() + timeout
    while True:
        info = retry(lambda: _get_file(name, api_key, base), attempts=4, label="查询文件状态", log=log)
        state = info.get("state")
        if state == "ACTIVE":
            return info
        if state == "FAILED":
            raise ProviderError(f"Gemini 处理文件失败: {json.dumps(info)[:500]}")
        if time.time() > deadline:
            raise ProviderError(f"等待 Gemini 处理文件超时（state={state}）", retryable=True)
        time.sleep(interval)


def gemini_delete(name, api_key, base=None):
    base = (base or GEMINI_BASE).rstrip("/")
    try:
        resp = _open("DELETE", f"{base}/v1beta/{name}?key={api_key}", timeout=60)
        with resp:
            resp.read()
    except ProviderError:
        pass  # 删不掉不影响结果，Files API 自己会过期


def _is_official(base):
    return not base or "generativelanguage.googleapis.com" in base


def _thinking_config(model, base=None):
    """2.5-flash 系列关掉思考，转写更快；第三方端点不传，避免不认这个字段。"""
    if not _is_official(base):
        return None
    m = (model or "").lower()
    if m.startswith("gemini-2.5-flash") or m.startswith("gemini-flash"):
        return {"thinkingBudget": 0}
    return None


def gemini_transcribe(file_uri, mime, api_key, prompt, model="gemini-2.5-flash",
                      base=None, timeout=1800, max_output_tokens=65536, log=None):
    """调用 generateContent，返回 (text, meta)。带重试。"""
    base = (base or GEMINI_BASE).rstrip("/")
    url = _gemini_url(base, model) + f"?key={api_key}"
    file_part = {"fileData": {"fileUri": file_uri}}
    if mime:
        file_part["fileData"]["mimeType"] = mime
    gen = {"temperature": 0, "maxOutputTokens": max_output_tokens}
    tc = _thinking_config(model, base)
    if tc:
        gen["thinkingConfig"] = tc
    payload = {
        "contents": [{"role": "user", "parts": [file_part, {"text": prompt}]}],
        "generationConfig": gen,
    }

    headers = {"x-goog-api-key": api_key}
    if not _is_official(base):
        headers["Authorization"] = f"Bearer {api_key}"

    def attempt():
        data = _post_json(url, payload, headers, timeout=timeout)
        cands = data.get("candidates") or []
        if not cands:
            raise ProviderError(f"Gemini 没有返回候选: {json.dumps(data.get('promptFeedback') or data)[:500]}",
                                retryable=True)
        cand = cands[0]
        parts = (cand.get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        finish = cand.get("finishReason")
        if not text.strip():
            raise ProviderError(f"Gemini 返回空文本（finishReason={finish}）", retryable=True)
        meta = {
            "model": model,
            "finish_reason": finish,
            "truncated": finish == "MAX_TOKENS",
            "usage": data.get("usageMetadata"),
        }
        return text.strip(), meta

    return retry(attempt, attempts=5, base=3.0, label="Gemini 转写", log=log)


def gemini_transcribe_inline(audio_b64, mime, api_key, prompt, model="gemini-2.5-flash",
                             base=None, timeout=1800, max_output_tokens=65536, log=None):
    """把音频以 inline_data 直接塞进 generateContent（第三方 Gemini 兼容端点用）。"""
    base = (base or GEMINI_BASE).rstrip("/")
    url = _gemini_url(base, model) + f"?key={api_key}"
    gen = {"temperature": 0, "maxOutputTokens": max_output_tokens}
    tc = _thinking_config(model, base)
    if tc:
        gen["thinkingConfig"] = tc
    payload = {
        "contents": [{"role": "user", "parts": [
            {"inlineData": {"mimeType": mime, "data": audio_b64}},
            {"text": prompt},
        ]}],
        "generationConfig": gen,
    }

    headers = {"x-goog-api-key": api_key}
    if not _is_official(base):
        headers["Authorization"] = f"Bearer {api_key}"

    def attempt():
        data = _post_json_tokens(url, payload, headers, timeout, log)
        cands = data.get("candidates") or []
        if not cands:
            raise ProviderError(f"Gemini 没有返回候选: {json.dumps(data.get('promptFeedback') or data)[:500]}",
                                retryable=True)
        cand = cands[0]
        parts = (cand.get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        finish = cand.get("finishReason")
        if not text.strip():
            raise ProviderError(f"Gemini 返回空文本（finishReason={finish}）", retryable=True)
        return text.strip(), {
            "model": model, "finish_reason": finish,
            "truncated": finish == "MAX_TOKENS",
            "usage": data.get("usageMetadata"),
        }

    return retry(attempt, attempts=5, base=3.0, label="Gemini 转写(inline)", log=log)


def endpoint_for(style, base, model):
    """返回该格式实际请求的 URL（只用于日志/排查）。"""
    try:
        if style == "openai":
            return _openai_audio_url(base)
        if style == "openai-audio":
            return _openai_audio_upload_url(base)
        if style == "anthropic":
            return _anthropic_url(base)
        if style in ("gemini", "gemini-inline"):
            return _gemini_url(base, model)
    except Exception:  # noqa: BLE001
        pass
    return ""


# ---------------------------------------------------------------- Gemini 转写：OpenAI 兼容中转

def _openai_audio_url(base_url):
    url = (base_url or "").rstrip("/")
    if not url:
        raise ProviderError("OpenAI 兼容转写需要填 Base URL")
    if url.endswith("/chat/completions"):
        return url
    if url.endswith("/v1"):
        return url + "/chat/completions"
    return url + "/v1/chat/completions"


def openai_audio_transcribe(base_url, api_key, model, prompt, audio_b64, audio_format="mp3",
                            timeout=1800, max_tokens=65536, log=None):
    """用 OpenAI 兼容的 chat/completions 接口转写音频（Zenmux / OpenRouter / Kouri Ai 等）。

    音频以 base64 内联在 input_audio 里。返回 (text, meta)。
    """
    url = _openai_audio_url(base_url)
    payload = {
        "model": model,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "input_audio", "input_audio": {"data": audio_b64, "format": audio_format}},
            ],
        }],
        "temperature": 0,
        "max_tokens": max_tokens,
        "stream": False,
    }
    headers = {"Authorization": f"Bearer {api_key}"}

    def attempt():
        data = _post_json_tokens(url, payload, headers, timeout, log)
        choices = data.get("choices") or []
        if not choices:
            raise ProviderError(f"转写接口没有返回 choices: {json.dumps(data)[:500]}", retryable=True)
        msg = choices[0].get("message") or {}
        text = msg.get("content") or ""
        if isinstance(text, list):
            text = "".join(p.get("text", "") for p in text if isinstance(p, dict))
        if not text.strip():
            raise ProviderError(f"转写接口返回空内容: {json.dumps(data)[:500]}", retryable=True)
        meta = {
            "model": model,
            "usage": data.get("usage"),
            "finish_reason": choices[0].get("finish_reason"),
        }
        return text.strip(), meta

    return retry(attempt, attempts=5, base=3.0, label="转写(OpenAI 兼容)", log=log)


def _openai_audio_upload_url(base_url):
    """把 base 归一化成 OpenAI 兼容的音频转写上传地址 .../audio/transcriptions。"""
    url = (base_url or "").rstrip("/")
    if not url:
        raise ProviderError("OpenAI 兼容音频上传需要填 Base URL")
    if url.endswith("/audio/transcriptions"):
        return url
    if url.endswith("/chat/completions"):
        return url[: -len("/chat/completions")] + "/audio/transcriptions"
    if url.endswith("/v1"):
        return url + "/audio/transcriptions"
    return url + "/v1/audio/transcriptions"


def _multipart_field(boundary, name, value):
    return (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
        f"{value}\r\n"
    ).encode("utf-8")


def _multipart_file(boundary, name, filename, content_type, data):
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode("utf-8")
    return head + data + b"\r\n"


def openai_audio_upload(base_url, api_key, model, prompt, file_path,
                        timeout=1800, log=None):
    """把音频文件以 multipart/form-data 上传到 OpenAI 兼容的 /audio/transcriptions。

    和 openai_audio_transcribe 的区别：音频不再 base64 内联进 chat/completions，
    而是作为文件字段上传（有些网关会把 input_audio 块丢掉）。返回 (text, meta)。
    """
    url = _openai_audio_upload_url(base_url)
    filename = os.path.basename(str(file_path)) or "audio.mp3"
    with open(file_path, "rb") as f:
        audio_bytes = f.read()

    def attempt():
        boundary = "----scribe" + uuid.uuid4().hex
        body = b"".join([
            _multipart_file(boundary, "file", filename, "audio/mpeg", audio_bytes),
            _multipart_field(boundary, "model", model),
            _multipart_field(boundary, "prompt", prompt),
            _multipart_field(boundary, "response_format", "json"),
            f"--{boundary}--\r\n".encode("utf-8"),
        ])
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
        }
        resp = _open("POST", url, headers, body, timeout)
        try:
            with resp:
                raw = resp.read()
        except (OSError, ValueError) as e:
            raise ProviderError(f"连接被中止: {e}", retryable=True) from None
        finally:
            _untrack(resp)

        text = ""
        data = None
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            data = None
        if isinstance(data, dict):
            text = data.get("text") or ""
        elif isinstance(data, str):
            text = data
        else:
            # 不是 JSON：当纯文本收下（少数网关直接回文字稿）
            text = raw.decode("utf-8", "replace")
        if not str(text).strip():
            raise ProviderError(f"音频上传接口返回空文本: {raw[:500]!r}", retryable=True)
        meta = {"model": model, "usage": (data or {}).get("usage") if isinstance(data, dict) else None}
        return str(text).strip(), meta

    return retry(attempt, attempts=5, base=3.0, label="转写(OpenAI 音频上传)", log=log)


def anthropic_audio_transcribe(base_url, api_key, model, prompt, audio_b64, media_type="audio/mpeg",
                               timeout=1800, max_tokens=65536, log=None):
    """用 Anthropic Messages 格式转写音频（Zenmux / OpenRouter / Kouri Ai 等网关）。

    音频作为 content block：{"type":"audio","source":{"type":"base64","media_type":...,"data":...}}
    """
    url = _anthropic_url(base_url)
    payload = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "audio", "source": {"type": "base64", "media_type": media_type, "data": audio_b64}},
                {"type": "text", "text": prompt},
            ],
        }],
    }
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
    }

    def attempt():
        data = _post_json_tokens(url, payload, headers, timeout, log)
        blocks = data.get("content") or []
        text = "".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")
        if not text.strip():
            raise ProviderError(f"Anthropic 兼容转写返回空内容: {json.dumps(data)[:500]}", retryable=True)
        return text.strip(), {
            "model": model,
            "usage": data.get("usage"),
            "stop_reason": data.get("stop_reason"),
        }

    return retry(attempt, attempts=5, base=3.0, label="转写(Anthropic 兼容)", log=log)


# ---------------------------------------------------------------- 总结：OpenAI 兼容


def _openai_url(base_url):
    url = (base_url or "https://api.openai.com/v1").rstrip("/")
    if url.endswith("/chat/completions"):
        return url
    if url.endswith("/v1"):
        return url + "/chat/completions"
    return url + "/v1/chat/completions"


def openai_chat(base_url, api_key, model, system, user, max_tokens=4096, timeout=600, log=None):
    url = _openai_url(base_url)
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": user})
    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0.3,
        "stream": False,
    }
    headers = {"Authorization": f"Bearer {api_key}"}

    def attempt():
        data = _post_json(url, payload, headers, timeout)
        choices = data.get("choices") or []
        if not choices:
            raise ProviderError(f"OpenAI 兼容接口没有返回 choices: {json.dumps(data)[:500]}", retryable=True)
        msg = choices[0].get("message") or {}
        text = msg.get("content") or ""
        if isinstance(text, list):  # 少数实现返回分段 content
            text = "".join(p.get("text", "") for p in text if isinstance(p, dict))
        if not text.strip():
            raise ProviderError(f"OpenAI 兼容接口返回空内容: {json.dumps(data)[:500]}", retryable=True)
        return text.strip(), {"model": model, "usage": data.get("usage"),
                              "finish_reason": choices[0].get("finish_reason")}

    return retry(attempt, attempts=4, base=2.0, label="总结(OpenAI)", log=log)


# ---------------------------------------------------------------- 总结：Anthropic 兼容


def _anthropic_url(base_url):
    url = (base_url or "https://api.anthropic.com").rstrip("/")
    if url.endswith("/messages"):
        return url
    if url.endswith("/v1"):
        return url + "/messages"
    return url + "/v1/messages"


def anthropic_messages(base_url, api_key, model, system, user, max_tokens=4096, timeout=600, log=None):
    url = _anthropic_url(base_url)
    payload = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": user}],
    }
    if system:
        payload["system"] = system
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
    }

    def attempt():
        data = _post_json(url, payload, headers, timeout)
        blocks = data.get("content") or []
        text = "".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")
        if not text.strip():
            raise ProviderError(f"Anthropic 兼容接口返回空内容: {json.dumps(data)[:500]}", retryable=True)
        return text.strip(), {"model": model, "usage": data.get("usage"),
                              "stop_reason": data.get("stop_reason")}

    return retry(attempt, attempts=4, base=2.0, label="总结(Anthropic)", log=log)


# ---------------------------------------------------------------- 总结：Gemini 原生


def _gemini_url(base_url, model):
    url = (base_url or GEMINI_BASE).rstrip("/")
    if url.endswith(":generateContent"):
        return url
    if "/models/" in url:
        return url + ":generateContent"
    if url.endswith("/v1beta") or url.endswith("/v1"):
        return f"{url}/models/{model}:generateContent"
    return f"{url}/v1beta/models/{model}:generateContent"


def gemini_chat(base_url, api_key, model, system, user, max_tokens=4096, timeout=600, log=None):
    """用 Gemini 原生 generateContent 做总结（第三方 Gemini 兼容网关也可用）。"""
    url = _gemini_url(base_url, model)
    payload = {
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": {"temperature": 0.3, "maxOutputTokens": max_tokens},
    }
    if system:
        payload["systemInstruction"] = {"parts": [{"text": system}]}
    headers = {"x-goog-api-key": api_key}

    def attempt():
        data = _post_json(url, payload, headers, timeout)
        cands = data.get("candidates") or []
        if not cands:
            raise ProviderError(f"Gemini 总结没有返回候选: {json.dumps(data)[:500]}", retryable=True)
        cand = cands[0]
        parts = (cand.get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        if not text.strip():
            raise ProviderError(f"Gemini 总结返回空文本（finishReason={cand.get('finishReason')}）", retryable=True)
        return text.strip(), {"model": model, "usage": data.get("usageMetadata"),
                              "finish_reason": cand.get("finishReason")}

    return retry(attempt, attempts=4, base=2.0, label="总结(Gemini)", log=log)


# ---------------------------------------------------------------- 统一入口


SUMMARY_FORMATS = ("openai", "anthropic", "gemini")


def _summarize_one(fmt, cfg, system, user, max_tokens, timeout, log):
    if fmt == "anthropic":
        return anthropic_messages(cfg.get("base_url"), cfg.get("api_key"), cfg.get("model"),
                                  system, user, max_tokens, timeout, log=log)
    if fmt == "gemini":
        return gemini_chat(cfg.get("base_url"), cfg.get("api_key"), cfg.get("model"),
                           system, user, max_tokens, timeout, log=log)
    return openai_chat(cfg.get("base_url"), cfg.get("api_key"), cfg.get("model"),
                       system, user, max_tokens, timeout, log=log)


def summarize_once(cfg, system, user, max_tokens=4096, timeout=600, log=None):
    """cfg: {format: openai|anthropic|gemini|auto, base_url, api_key, model}

    format=auto 时按 base_url 猜首选格式，被拒（400/404/405/415/422/501）就换其他格式重试。
    """
    fmt = (cfg.get("format") or "openai").lower()
    if fmt == "auto":
        base = (cfg.get("base_url") or "").rstrip("/")
        if base.endswith("/messages") or "/anthropic" in base:
            first = "anthropic"
        elif base.endswith("/v1") or base.endswith("/chat/completions") or "openai" in base:
            first = "openai"
        elif "generativelanguage" in base or base.endswith("/v1beta"):
            first = "gemini"
        else:
            first = "openai"
        order = [first] + [f for f in SUMMARY_FORMATS if f != first]
    else:
        if fmt not in SUMMARY_FORMATS:
            raise ProviderError(f"不支持的总结接口格式: {fmt}")
        order = [fmt]

    last = None
    for i, f in enumerate(order):
        try:
            if i > 0 and log:
                log(f"总结改用 {f} 格式重试…")
            return _summarize_one(f, cfg, system, user, max_tokens, timeout, log)
        except ProviderError as e:
            last = e
            if not e.retryable and e.status in (400, 404, 405, 415, 422, 501):
                continue
            raise
    raise last