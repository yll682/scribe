#!/usr/bin/env python3
"""Scribe worker — 在能访问 Google 的机器上跑，负责真正的 Gemini 转写。

针对「国内服务器 ↔ 境外服务链路不稳定」做了这些事：
  - 领任务带租约（lease）+ 心跳线程；worker 掉线后任务会被自动回收重排
  - 下载原文件支持 Range 断点续传，断了从断点接着下
  - Gemini 上传/转写/查询全部带指数退避重试（见 providers.retry）
  - 转写结果先落本地 spool 文件，再推给服务器；推送失败会一直重试，不会丢稿

用法：
    SCRIBE_SERVER=http://你的服务器:8787 SCRIBE_WORKER_TOKEN=xxx \
    GEMINI_API_KEY=xxx python3 worker.py --once

    python3 worker.py            # 常驻轮询
    python3 worker.py --once     # 只处理一个任务就退出
    python3 worker.py 本地文件    # 本机转写，只把文字稿推给服务器

环境变量：
    SCRIBE_SERVER        网站地址（默认 http://127.0.0.1:8787）
    SCRIBE_WORKER_TOKEN  网站「设置」页里显示的 worker token
    GEMINI_API_KEY       Gemini API Key（留空则用网站设置里存的那把）
    GEMINI_BASE_URL      可选，默认官方地址
    HTTPS_PROXY          国内机器走代理时设置，例如 http://127.0.0.1:7890
    SCRIBE_WORK_TMP      临时目录（默认系统 tmp）
    SCRIBE_SPOOL         结果暂存目录（默认 <SCRIBE_WORK_TMP>/scribe-spool）
    SCRIBE_WORKER_ID     可选，worker 名字（默认 主机名-pid）
"""
from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import providers  # noqa: E402

SERVER = os.environ.get("SCRIBE_SERVER", "http://127.0.0.1:8787").rstrip("/")
TOKEN = os.environ.get("SCRIBE_WORKER_TOKEN", "")
POLL_SECONDS = float(os.environ.get("SCRIBE_POLL_SECONDS", "5"))
WORKER_ID = os.environ.get("SCRIBE_WORKER_ID") or f"{socket.gethostname()}-{os.getpid()}"
WORKER_VERSION = "1.5"
SPOOL_DIR = Path(os.environ.get("SCRIBE_SPOOL")
                 or Path(os.environ.get("SCRIBE_WORK_TMP") or tempfile.gettempdir()) / "scribe-spool")

# 当前任务是自己第几次领取（服务端 /next 返回的 attempts）。
# 所有 worker 请求都带上它，服务端据此判断「我是不是已经不是持有者了」。
_attempt = {"value": None}


# ---------------------------------------------------------------- 实时日志
# log() 除了打到 stdout，还会把当前任务的日志缓存起来，由后台线程推给服务器，
# 网页上就能实时看到「下载中 / 第 2/5 段上传 / 重试第 1 次 / 仍在转写（已用 3 分钟）」。
_log_lock = threading.Lock()
_log_state = {"jid": None, "buf": [], "thread": None, "last_push": 0.0, "started": 0.0}


# ---------------------------------------------------------------- 取消
_cancel = {"flag": False, "jid": None, "interval": 5.0}


def is_cancelled():
    return bool(_cancel["flag"])


def _cancel_watcher():
    """转写期间每 N 秒问一次服务器：这个任务是不是被取消了。"""
    while True:
        time.sleep(_cancel["interval"])
        jid = _cancel["jid"]
        if not jid or _cancel["flag"]:
            continue
        try:
            d = _req("GET", f"/api/worker/{jid}/status", timeout=15)
        except Exception:  # noqa: BLE001
            continue
        if d.get("stale"):
            # 任务已经被别的 worker 重新领取：停手，别再重复计费
            _cancel["flag"] = True
            log("任务已被重新领取，停止本次处理以免重复计费")
            providers.abort_active()
            continue
        if d.get("cancelled"):
            _cancel["flag"] = True
            log("检测到任务已被取消，正在中止…")
            providers.abort_active()


def start_cancel_watch(jid, interval=5.0):
    _cancel["jid"] = jid
    _cancel["flag"] = False
    _cancel["interval"] = max(1.0, float(interval or 5.0))
    providers.set_cancel_check(is_cancelled)
    t = threading.Thread(target=_cancel_watcher, daemon=True)
    t.start()


def stop_cancel_watch():
    _cancel["jid"] = None
    _cancel["flag"] = False
    providers.set_cancel_check(None)


def log(msg):
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)
    with _log_lock:
        jid = _log_state["jid"]
        if not jid:
            return
        text = msg
        prefix = f"[{jid}] "
        if text.startswith(prefix):
            text = text[len(prefix):]
        _log_state["buf"].append({"ts": time.time(), "msg": text})


def _push_logs(jid, batch):
    if not batch:
        return True
    try:
        _req("POST", f"/api/worker/{jid}/log",
             data=json.dumps({"entries": batch}).encode("utf-8"),
             headers={"Content-Type": "application/json"}, timeout=20)
        return True
    except Exception:  # noqa: BLE001
        return False


def _log_flusher():
    """每 1.5 秒把缓冲的日志推给服务器；长时间没日志时补一条「仍在转写」。"""
    while True:
        time.sleep(1.5)
        with _log_lock:
            jid = _log_state["jid"]
            if not jid:
                continue
            batch = _log_state["buf"]
            _log_state["buf"] = []
            idle = time.time() - _log_state["last_push"]
            started = _log_state["started"]
        if batch:
            ok = _push_logs(jid, batch)
            if ok:
                with _log_lock:
                    _log_state["last_push"] = time.time()
            else:
                with _log_lock:
                    if _log_state["jid"] == jid:
                        _log_state["buf"] = (batch + _log_state["buf"])[-200:]
            continue
        if idle >= 30:
            elapsed = int(time.time() - started)
            _push_logs(jid, [{"ts": time.time(), "msg": f"仍在处理中…（已用时 {elapsed // 60} 分 {elapsed % 60} 秒）"}])
            with _log_lock:
                _log_state["last_push"] = time.time()


def start_job_log(jid):
    with _log_lock:
        _log_state["jid"] = jid
        _log_state["buf"] = []
        _log_state["last_push"] = time.time()
        _log_state["started"] = time.time()
        if _log_state["thread"] is None:
            t = threading.Thread(target=_log_flusher, daemon=True)
            t.start()
            _log_state["thread"] = t


def stop_job_log():
    """任务结束：把剩余日志推完再清空上下文。"""
    with _log_lock:
        jid = _log_state["jid"]
        batch = _log_state["buf"]
        _log_state["buf"] = []
        _log_state["jid"] = None
    if jid and batch:
        _push_logs(jid, batch)


def _req(method, path, data=None, headers=None, timeout=120):
    url = SERVER + path
    h = {"X-Worker-Token": TOKEN, "X-Worker-Id": WORKER_ID, "X-Worker-Version": WORKER_VERSION}
    if _attempt["value"] is not None:
        h["X-Worker-Attempt"] = str(_attempt["value"])
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
    except urllib.error.HTTPError as e:
        detail = e.read(2000).decode("utf-8", "replace")
        raise RuntimeError(f"{method} {path} -> HTTP {e.code}: {detail}") from None
    if not body or not body.strip():
        # 服务端每个接口都会回 JSON；空 body 说明响应被反代/链路吞了。
        # 以前这里静默返回 {}，导致「任务已被领取但 worker 什么都没收到」时
        # 日志里一条记录都没有，只能干等整个租约过期。
        raise RuntimeError(f"{method} {path} -> 空响应（响应体为空，可能被反代或链路丢掉）")
    try:
        return json.loads(body.decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(
            f"{method} {path} -> 返回不是 JSON（{e}）：{body[:200]!r}") from None


def _req_retry(method, path, data=None, headers=None, timeout=120, attempts=8, label=""):
    """对服务器请求做重试（服务器可能短暂不可达）。4xx 不重试。"""
    delay = 2.0
    for i in range(attempts):
        try:
            return _req(method, path, data, headers, timeout)
        except RuntimeError as e:
            msg = str(e)
            if "HTTP 4" in msg and "HTTP 429" not in msg:
                raise
            if i == attempts - 1:
                raise
            log(f"{label or path} 第 {i + 1} 次失败（{msg[:120]}），{delay:.0f}s 后重试")
            time.sleep(delay)
            delay = min(delay * 2, 60)


# ---------------------------------------------------------------- 心跳


class Heartbeat(threading.Thread):
    """转写期间定期续租，避免任务被当成掉线回收。"""

    def __init__(self, jid, interval=60, attempt=None):
        super().__init__(daemon=True)
        self.jid = jid
        self.interval = interval
        self.attempt = attempt
        self.stop_evt = threading.Event()
        self.fail_count = 0
        self.use_get = False

    # ---- 单次心跳

    def _path(self):
        p = f"/api/worker/{self.jid}/heartbeat"
        if self.attempt is not None:
            p += f"?attempt={self.attempt}"
        return p

    def _beat_once(self):
        """发一次心跳。POST 带 JSON body（空 body 的 POST 容易被反代/网关拒掉）；
        连续失败 3 次后改用 GET。"""
        path = self._path()
        if self.use_get:
            return _req("GET", path, timeout=30)
        return _req("POST", path, data=b"{}",
                    headers={"Content-Type": "application/json"}, timeout=30)

    def _note_failure(self, err):
        """心跳失败：第 1 次失败和之后每 5 次失败各记一条日志，别刷屏。"""
        self.fail_count += 1
        if self.fail_count == 1 or self.fail_count % 5 == 0:
            log(f"[{self.jid}] 心跳失败第 {self.fail_count} 次（不影响转写）：{err}")
        if self.fail_count >= 3 and not self.use_get:
            self.use_get = True
            log(f"[{self.jid}] 心跳连续失败 {self.fail_count} 次，改用 GET 心跳")

    def _handle_stale(self):
        """服务端说我已经不是任务持有者了（任务被别人重新领取）→ 停止本次处理。"""
        log(f"[{self.jid}] 任务已被重新领取，停止本次处理以免重复计费")
        _cancel["flag"] = True
        providers.abort_active()

    def _beat(self):
        """一次心跳：失败立刻重试一次（间隔 2s）。返回 True 表示成功。"""
        for i in range(2):
            try:
                d = self._beat_once()
            except RuntimeError as e:
                if "HTTP 409" in str(e):
                    # 任务状态变了（可能是被取消）
                    try:
                        d = _req("GET", f"/api/worker/{self.jid}/status", timeout=15)
                        if d.get("cancelled"):
                            _cancel["flag"] = True
                            log(f"[{self.jid}] 检测到任务已被取消，正在中止…")
                            providers.abort_active()
                            return True
                    except Exception:  # noqa: BLE001
                        pass
                if i == 0:
                    time.sleep(2)
                    continue
                self._note_failure(e)
                return False
            except Exception as e:  # noqa: BLE001
                if i == 0:
                    time.sleep(2)
                    continue
                self._note_failure(e)
                return False
            self.fail_count = 0
            if isinstance(d, dict) and d.get("stale"):
                self._handle_stale()
                return True
            return True
        return False

    def beat_now(self):
        """立刻同步发一次心跳（拿到任务后马上确认，让服务端把短确认租约续满）。"""
        return self._beat()

    def run(self):
        while not self.stop_evt.wait(self.interval):
            self._beat()
            if _cancel["flag"]:
                return

    def stop(self):
        self.stop_evt.set()


# ---------------------------------------------------------------- 下载（断点续传）


def download_file(job, dest_dir, attempts=8):
    """下载原文件，支持 Range 续传。返回本地路径。"""
    name = job.get("filename") or "input.bin"
    dest = dest_dir / name
    path = job["file_url"]
    delay = 2.0
    for i in range(attempts):
        have = dest.stat().st_size if dest.exists() else 0
        headers = {"X-Worker-Token": TOKEN, "X-Worker-Id": WORKER_ID}
        if have:
            headers["Range"] = f"bytes={have}-"
        req = urllib.request.Request(SERVER + path, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=600) as resp:
                status = resp.status
                if have and status == 200:
                    # 服务器不支持 Range，只能重下
                    have = 0
                mode = "ab" if (have and status == 206) else "wb"
                total = job.get("size") or 0
                next_mark = 0.25
                with open(dest, mode) as f:
                    while True:
                        if is_cancelled():
                            raise providers.Cancelled("任务已取消")
                        chunk = resp.read(1024 * 256)
                        if not chunk:
                            break
                        f.write(chunk)
                        if total:
                            done = f.tell()
                            if done / total >= next_mark:
                                log(f"[{job['id']}] 下载 {done * 100 // total}%（{done // 1024} / {total // 1024} KB）")
                                next_mark += 0.25
            total = job.get("size") or 0
            got = dest.stat().st_size
            if total and got < total:
                raise IOError(f"下载不完整 {got}/{total}")
            return dest
        except urllib.error.HTTPError as e:
            if e.code == 416:
                # 已经下完了
                return dest
            if e.code in (401, 403, 404, 410):
                raise RuntimeError(f"下载失败 HTTP {e.code}") from None
            if i == attempts - 1:
                raise
            log(f"[{job['id']}] 下载 HTTP {e.code}，{delay:.0f}s 后重试")
        except Exception as e:  # noqa: BLE001
            if i == attempts - 1:
                raise
            log(f"[{job['id']}] 下载中断（{e}），{delay:.0f}s 后从断点续传")
        time.sleep(delay)
        delay = min(delay * 2, 60)
    raise RuntimeError("下载失败")


# ---------------------------------------------------------------- 音频处理


def probe_duration(path):
    if not shutil.which("ffprobe"):
        return None
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=60,
        )
        return float(out.stdout.strip())
    except Exception:  # noqa: BLE001
        return None


def detect_silences(path, noise_db=-35.0, min_dur=0.35, timeout=3600):
    """用 ffmpeg silencedetect 找出静音区间，返回 [(start, end), ...]。"""
    if not shutil.which("ffmpeg"):
        return []
    try:
        out = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-vn",
             "-af", f"silencedetect=noise={noise_db}dB:d={min_dur}", "-f", "null", "-"],
            capture_output=True, text=True, timeout=timeout,
        )
    except Exception:  # noqa: BLE001
        return []
    silences = []
    start = None
    for line in out.stderr.splitlines():
        if "silence_start:" in line:
            try:
                start = float(line.split("silence_start:")[1].split()[0])
            except (IndexError, ValueError):
                start = None
        elif "silence_end:" in line and start is not None:
            try:
                end = float(line.split("silence_end:")[1].split()[0])
            except (IndexError, ValueError):
                continue
            silences.append((start, end))
            start = None
    if start is not None:
        silences.append((start, float("inf")))
    return silences


def plan_cuts(duration, chunk_seconds, silences, min_chunk=None):
    """把总时长切成若干段，切点尽量落在静音中间，避免切在字/句中间。

    返回 [(start, end), ...]。找不到静音就退回按时间等分。
    """
    if not duration or duration <= chunk_seconds * 1.2:
        return [(0.0, float(duration or 0.0))]
    if min_chunk is None:
        min_chunk = min(60.0, chunk_seconds * 0.5)
    window = max(3.0, chunk_seconds * 0.25)
    cuts = []
    target = float(chunk_seconds)
    while target < duration - min_chunk:
        best = None
        for s, e in silences:
            mid = (s + min(e, duration)) / 2.0
            if abs(mid - target) <= window and (best is None or abs(mid - target) < abs(best - target)):
                best = mid
        if best is None:
            best = target
        if cuts and best <= cuts[-1] + min_chunk:
            best = cuts[-1] + min_chunk
        if best >= duration - min_chunk:
            break
        cuts.append(best)
        target = best + chunk_seconds
    bounds = [0.0] + cuts + [float(duration)]
    return [(bounds[i], bounds[i + 1]) for i in range(len(bounds) - 1)]


def cut_segments(path, segments, out_dir):
    """按 plan_cuts 的区间切出 m4a 片段（重编码，切点精确）。"""
    if not shutil.which("ffmpeg"):
        return [path]
    out_dir.mkdir(parents=True, exist_ok=True)
    parts = []
    for i, (a, b) in enumerate(segments):
        out = out_dir / f"part_{i:03d}.m4a"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", f"{a:.3f}", "-t", f"{max(0.1, b - a):.3f}",
             "-i", str(path), "-vn", "-c:a", "aac", "-b:a", "64k", str(out)],
            check=True, timeout=3600,
        )
        parts.append(out)
    return parts or [path]


def to_mp3(path, out_path):
    """转成 mp3（各家网关对 m4a/aac/ogg 的 mime 支持不一致，mp3 最稳）。

    已经是 mp3 且能解码的也重编码一次（统一采样率/码率，体积可控）。
    转不了（没有 ffmpeg、或文件本身不是可解码音频）就原样返回，让上层按原格式发。
    """
    if not shutil.which("ffmpeg"):
        return path
    if Path(out_path) == Path(path):
        out_path = Path(path).with_name(Path(path).stem + ".conv.mp3")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(path), "-vn",
             "-c:a", "libmp3lame", "-b:a", "64k", str(out_path)],
            check=True, timeout=3600, capture_output=True,
        )
    except Exception:  # noqa: BLE001
        try:
            Path(out_path).unlink()
        except OSError:
            pass
        return path
    return out_path


ALL_STYLES = ("gemini", "gemini-inline", "openai", "openai-audio", "anthropic")


def resolve_style(gemini):
    """决定用哪种接口：gemini（官方 Files API）/ gemini-inline / openai / openai-audio / anthropic。"""
    style = (gemini.get("api_style") or "auto").lower()
    base = (gemini.get("base_url") or "").rstrip("/")
    if style != "auto":
        return style
    if not base or "generativelanguage.googleapis.com" in base:
        return "gemini"
    if base.endswith("/audio/transcriptions"):
        return "openai-audio"
    if base.endswith("/chat/completions") or base.endswith("/v1"):
        return "openai"
    if base.endswith("/messages") or "/anthropic" in base:
        return "anthropic"
    return "gemini-inline"


# 各网关对「本地音频」最靠谱的协议顺序（来自各家文档）：
#   Zenmux：Anthropic 协议的音频必须用 gs:// 链接（base64 会被丢），本地文件官方建议走 Vertex AI；
#   OpenRouter：chat/completions 的 input_audio 支持 mp3/wav 等格式；
#   Kouri Ai：chat/completions 会把 input_audio 块丢掉，先走 /audio/transcriptions 上传文件。
_GATEWAY_STYLE_ORDER = {
    "zenmux.ai": ["gemini-inline", "openai", "openai-audio", "anthropic", "gemini"],
    "openrouter.ai": ["openai", "openai-audio", "anthropic", "gemini-inline", "gemini"],
    "kourichat.com": ["openai-audio", "openai", "gemini-inline", "anthropic", "gemini"],
}


def style_candidates(gemini):
    """自动模式下按优先级排好的候选方式；显式指定则只用那一种。

    已知网关按各家文档给的顺序排（Zenmux 先走 Vertex AI 内联），
    其他地址按 URL 猜首选，失败时依次换其他格式重试。
    """
    style = (gemini.get("api_style") or "auto").lower()
    first = resolve_style(gemini)
    if style != "auto":
        return [first]
    base = (gemini.get("base_url") or "").rstrip("/")
    for host, order in _GATEWAY_STYLE_ORDER.items():
        if host in base:
            return list(order)
    return [first] + [x for x in ("openai", "gemini-inline", "anthropic", "gemini") if x != first]


SPEAKER_RE = re.compile(r"说话人\s*(\d+)")


def speakers_in(text):
    return sorted({int(m) for m in SPEAKER_RE.findall(text or "")})


def build_chunk_prompt(base_prompt, index, total, prev_tail, speakers, offset):
    """给第 index 段拼提示词：带上文结尾和已出现的说话人编号，保证跨段连贯。"""
    if total <= 1:
        return base_prompt
    lines = [base_prompt, "", f"这是整段音视频的第 {index + 1}/{total} 段，起始时间约 {offset:.0f} 秒。"]
    if speakers:
        names = "、".join(f"说话人{n}" for n in speakers)
        lines.append(f"前面已经出现过的说话人：{names}。请沿用这些编号，不要重新编号；只有出现新说话人才用新编号。")
    if prev_tail:
        lines.append("上一段结尾的文字是：")
        lines.append(prev_tail)
        lines.append("请紧接着它继续写，不要重复这段内容；如果上一段最后一句没说完，请把它补完整。")
    return "\n".join(lines)


def join_chunks(texts):
    """拼接片段文字：上一段没说完（结尾没有句末标点）就直接接上，否则空行分隔。"""
    out = ""
    for t in texts:
        t = (t or "").strip()
        if not t:
            continue
        if not out:
            out = t
        elif out[-1] in "。！？!?…\"”』）)】":
            out += "\n\n" + t
        else:
            out += t
    return out


# 各家网关的三种协议地址不一样：用户只填了一个 base，换格式重试时要换成对应的地址。
_GATEWAY_BASES = {
    "zenmux.ai": {
        "openai": "https://zenmux.ai/api/v1",
        "openai-audio": "https://zenmux.ai/api/v1",
        "anthropic": "https://zenmux.ai/api/anthropic",
        "gemini": "https://zenmux.ai/api/vertex-ai",
        "gemini-inline": "https://zenmux.ai/api/vertex-ai",
    },
    "openrouter.ai": {
        "openai": "https://openrouter.ai/api/v1",
        "openai-audio": "https://openrouter.ai/api/v1",
        "anthropic": "https://openrouter.ai/api",
        "gemini": "https://openrouter.ai/api/v1beta",
        "gemini-inline": "https://openrouter.ai/api/v1beta",
    },
    "kourichat.com": {
        "openai": "https://api.kourichat.com/v1",
        "openai-audio": "https://api.kourichat.com/v1",
        "anthropic": "https://api.kourichat.com/v1",
        "gemini": "https://api.kourichat.com",
        "gemini-inline": "https://api.kourichat.com",
    },
}


def style_base(style, base):
    """把用户填的 base 换成该格式对应的地址（只对已知网关做映射，其他原样返回）。"""
    b = (base or "").rstrip("/")
    if not b:
        return base
    for host, table in _GATEWAY_BASES.items():
        if host in b:
            return table.get(style, b)
    return b


def transcribe_part(part, part_mime, gemini, api_key, base, model, prompt,
                    style, max_inline_mb, chunk_seconds, log):
    """转写单个片段。自动模式下如果首选接口失败，会依次换其他格式重试。"""
    candidates = style_candidates(gemini)
    if style not in candidates:
        candidates = [style] + candidates
    last_err = None
    for idx, st in enumerate(candidates):
        try:
            if idx > 0:
                log(f"  改用 {st} 方式重试…")
            ep = providers.endpoint_for(st, style_base(st, base), model)
            if ep:
                log(f"  {st} → {ep}")
            text, meta = _transcribe_part_once(part, part_mime, api_key, base, model, prompt,
                                               st, max_inline_mb, chunk_seconds, log)
            meta = dict(meta or {})
            meta["style"] = st
            return text, meta
        except providers.ProviderError as e:
            last_err = e
            # 只有「这个端点不认这种格式」才换格式；网络/限流类错误直接抛给上层重试
            if not e.retryable and e.status in (400, 404, 405, 415, 422, 501):
                log(f"  {st} 方式不被接受（{e.status}）：{str(e)[:300]}")
                continue
            raise
    raise last_err


def _transcribe_part_once(part, part_mime, api_key, base, model, prompt,
                          style, max_inline_mb, chunk_seconds, log):
    base = style_base(style, base)
    # 所有接口都先把音频统一成 mp3：各家网关对 m4a/aac/ogg/video 的 mime 支持不一致，
    # 而 mp3 是三家都明确支持的格式（deep-chat 也是只认 mp3/wav，其余按 mp3 处理）。
    send_path = to_mp3(part, part.with_suffix(".mp3"))
    send_mime, fmt = "audio/mpeg", "mp3"
    if send_path != part:
        log(f"  已转成 mp3（{send_path.stat().st_size // 1024} KB）")

    if style == "gemini":
        info = providers.gemini_upload(str(send_path), send_mime, api_key,
                                       display_name=f"{send_path.name}", base=base, log=log)
        try:
            active = providers.gemini_wait_active(info["name"], api_key, base=base, log=log)
            uri = active.get("uri") or info.get("uri")
            log("  转写中…")
            return providers.gemini_transcribe(
                uri, send_mime, api_key, prompt, model=model, base=base, log=log
            )
        finally:
            providers.gemini_delete(info["name"], api_key, base=base)

    size_mb = send_path.stat().st_size / 1048576
    if style == "openai-audio":
        # 上传文件：不做 base64，也不受内联上限限制
        url = providers.endpoint_for(style, base, model)
        log(f"  上传音频文件（{send_path.stat().st_size // 1024} KB）→ {url}")
        return providers.openai_audio_upload(
            base, api_key, model, prompt, str(send_path), log=log
        )
    if size_mb > max_inline_mb:
        raise RuntimeError(
            f"片段有 {size_mb:.1f} MB，超过内联上限 {max_inline_mb:.0f} MB；"
            f"请把「长音频分段长度」调小（当前 {chunk_seconds} 秒）"
        )
    b64 = base64.b64encode(send_path.read_bytes()).decode("ascii")
    log(f"  转写中（内联 {size_mb:.1f} MB）…")
    if style == "openai":
        return providers.openai_audio_transcribe(
            base, api_key, model, prompt, b64, audio_format=fmt, log=log
        )
    if style == "anthropic":
        return providers.anthropic_audio_transcribe(
            base, api_key, model, prompt, b64, media_type=send_mime, log=log
        )
    return providers.gemini_transcribe_inline(
        b64, send_mime, api_key, prompt, model=model, base=base, log=log
    )


def transcribe_file(path, mime, gemini, work_dir):
    api_key = os.environ.get("GEMINI_API_KEY") or gemini.get("api_key") or ""
    if not api_key:
        raise RuntimeError("没有 Gemini API Key（worker 环境变量或网站设置里都没配）")
    base = os.environ.get("GEMINI_BASE_URL") or gemini.get("base_url") or None
    model = gemini.get("model") or "gemini-2.5-flash"
    prompt = gemini.get("prompt") or "请把这段音视频完整转写成文字稿，只输出文字稿本身。"

    style = resolve_style(gemini)
    log(f"  接口方式：{style}")
    if base and ("zenmux.ai" in base or "openrouter.ai" in base) and "/" not in (model or ""):
        log(f"  提示：{base.split('/')[2]} 的模型名通常要带厂商前缀（如 google/{model}），"
            f"否则网关可能路由到不支持音频的模型")
    duration = probe_duration(path)
    chunk_seconds = int(gemini.get("chunk_seconds") or 1800)
    context_chars = int(gemini.get("context_chars") or 300)
    max_inline_mb = float(gemini.get("max_inline_mb") or 15)
    parts = [path]
    segments = [(0.0, float(duration or 0.0))]
    if duration and duration > chunk_seconds * 1.2:
        silences = []
        if gemini.get("split_at_silence", True):
            log("  分析静音位置，寻找合适的切点…")
            silences = detect_silences(path, float(gemini.get("silence_db") or -35.0),
                                       float(gemini.get("silence_min") or 0.35))
            log(f"  找到 {len(silences)} 段静音")
        segments = plan_cuts(duration, chunk_seconds, silences)
        log(f"  切成 {len(segments)} 段：" + ", ".join(f"{a:.0f}-{b:.0f}s" for a, b in segments))
        parts = cut_segments(path, segments, work_dir / "chunks")

    texts = []
    metas = []
    seen_speakers = set()
    prev_tail = ""
    t_start = time.time()
    for i, part in enumerate(parts):
        if is_cancelled():
            raise providers.Cancelled("任务已取消")
        part_mime = mime if part == path else "audio/mp4"
        offset = segments[i][0] if i < len(segments) else 0.0
        chunk_prompt = build_chunk_prompt(prompt, i, len(parts), prev_tail,
                                          sorted(seen_speakers), offset)
        log(f"  片段 {i + 1}/{len(parts)} 处理中（{part.stat().st_size // 1024} KB）")
        text, meta = transcribe_part(part, part_mime, gemini, api_key, base, model,
                                     chunk_prompt, style, max_inline_mb, chunk_seconds, log)
        texts.append(text)
        metas.append(meta)
        seen_speakers.update(speakers_in(text))
        prev_tail = text[-context_chars:] if context_chars > 0 else ""
        log(f"  片段 {i + 1}/{len(parts)} 完成（{len(text)} 字，累计 {time.time() - t_start:.0f}s）")
        if is_cancelled():
            raise providers.Cancelled("任务已取消")
    used_style = (metas[-1].get("style") if metas else style) or style
    return join_chunks(texts), {
        "style": used_style,
        "parts": len(parts),
        "duration": duration,
        "segments": [[round(a, 1), round(b, 1)] for a, b in segments],
        "speakers": sorted(seen_speakers),
        "calls": metas,
    }


# ---------------------------------------------------------------- 结果暂存与推送


def spool_path(jid):
    SPOOL_DIR.mkdir(parents=True, exist_ok=True)
    return SPOOL_DIR / f"{jid}.json"


def push_result(jid, transcript, meta, attempts=20):
    """把文字稿推给服务器；失败就退避重试，稿子已经在本地 spool 里不会丢。"""
    payload = json.dumps({"transcript": transcript, "meta": meta}).encode("utf-8")
    delay = 3.0
    for i in range(attempts):
        try:
            _req("POST", f"/api/worker/{jid}/result", data=payload,
                 headers={"Content-Type": "application/json"}, timeout=120)
            try:
                spool_path(jid).unlink()
            except OSError:
                pass
            return True
        except RuntimeError as e:
            if "HTTP 409" in str(e) and "取消" in str(e):
                log(f"[{jid}] 任务已取消，丢弃结果")
                try:
                    spool_path(jid).unlink()
                except OSError:
                    pass
                return False
            if "HTTP 4" in str(e) and "HTTP 429" not in str(e):
                log(f"[{jid}] 服务器拒收结果：{e}")
                return False
            log(f"[{jid}] 推送结果失败（{str(e)[:120]}），{delay:.0f}s 后重试；稿子已存在 {spool_path(jid)}")
        except Exception as e:  # noqa: BLE001
            log(f"[{jid}] 推送结果失败（{e}），{delay:.0f}s 后重试")
        time.sleep(delay)
        delay = min(delay * 2, 120)
    return False


def flush_spool():
    """启动时把上次没推成功的稿子补推上去。"""
    if not SPOOL_DIR.is_dir():
        return
    for f in sorted(SPOOL_DIR.glob("*.json")):
        try:
            data = json.loads(f.read_text())
        except Exception:  # noqa: BLE001
            continue
        jid = data.get("id") or f.stem
        log(f"补推上次未送达的结果：{jid}")
        if push_result(jid, data.get("transcript", ""), data.get("meta") or {}):
            log(f"补推成功：{jid}")


# ---------------------------------------------------------------- 任务处理


def handle_job(job, gemini, lease_seconds=300, cancel_check_seconds=5, attempt=None):
    jid = job["id"]
    if attempt is None:
        attempt = job.get("attempts")
    _attempt["value"] = attempt
    work_dir = Path(tempfile.mkdtemp(prefix=f"scribe-{jid}-", dir=os.environ.get("SCRIBE_WORK_TMP") or None))
    # 心跳间隔取租约的 1/3，保证租约不会因为心跳太慢而过期
    hb = Heartbeat(jid, interval=max(5.0, min(60.0, float(lease_seconds) / 3)), attempt=attempt)
    hb.start()
    # 服务端给 v1.4+ 的是一次短确认租约（ACK_SECONDS），拿到任务立刻确认一次把租约续满
    hb.beat_now()
    start_job_log(jid)
    start_cancel_watch(jid, cancel_check_seconds)
    try:
        log(f"[{jid}] 下载 {job.get('filename')} ({job.get('size')} bytes)")
        path = download_file(job, work_dir)
        mime = job.get("mime") or "application/octet-stream"
        log(f"[{jid}] 转写中（{mime}）…")
        t0 = time.time()
        text, meta = transcribe_file(path, mime, gemini, work_dir)
        if is_cancelled():
            raise providers.Cancelled("任务已取消")
        meta["elapsed_seconds"] = round(time.time() - t0, 1)
        meta["worker_id"] = WORKER_ID

        # 先落盘，再推送
        sp = spool_path(jid)
        sp.write_text(json.dumps({"id": jid, "transcript": text, "meta": meta}, ensure_ascii=False))
        log(f"[{jid}] 转写完成，{len(text)} 字，用时 {meta['elapsed_seconds']}s，推送结果…")
        if push_result(jid, text, meta):
            log(f"[{jid}] 已送达")
        else:
            log(f"[{jid}] 结果留在本地 spool，下次启动会补推")
    except providers.Cancelled:
        log(f"[{jid}] 已取消，停止处理")
    except Exception as e:  # noqa: BLE001
        log(f"[{jid}] 失败：{e}")
        try:
            _req_retry("POST", f"/api/worker/{jid}/fail",
                       data=json.dumps({"error": str(e)}).encode("utf-8"),
                       headers={"Content-Type": "application/json"}, timeout=60, attempts=5)
        except Exception as e2:  # noqa: BLE001
            log(f"[{jid}] 上报失败也失败了：{e2}")
    finally:
        stop_cancel_watch()
        stop_job_log()
        hb.stop()
        _attempt["value"] = None
        shutil.rmtree(work_dir, ignore_errors=True)


def run_local(path, title=""):
    """本机转写一个文件，只把文字稿推给服务器。适合大文件/不想上传原文件的场景。"""
    if not path.is_file():
        print(f"文件不存在：{path}", file=sys.stderr)
        return 2
    work_dir = Path(tempfile.mkdtemp(prefix="scribe-local-", dir=os.environ.get("SCRIBE_WORK_TMP") or None))
    try:
        mime = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        log(f"转写 {path.name}（{mime}）…")
        t0 = time.time()
        text, meta = transcribe_file(path, mime, {}, work_dir)
        meta["elapsed_seconds"] = round(time.time() - t0, 1)
        meta["local"] = True
        payload = {"title": title or path.stem, "filename": path.name,
                   "size": path.stat().st_size, "transcript": text, "meta": meta}
        d = _req_retry("POST", "/api/worker/import",
                       data=json.dumps(payload).encode("utf-8"),
                       headers={"Content-Type": "application/json"}, timeout=120, attempts=10)
        log(f"完成，{len(text)} 字，用时 {meta['elapsed_seconds']}s，任务 {d.get('id')}")
        return 0
    except Exception as e:  # noqa: BLE001
        print(f"失败：{e}", file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="只处理一个任务就退出")
    ap.add_argument("local", nargs="?", help="本地文件路径：直接在本机转写，只把文字稿推给服务器（不上传原文件）")
    ap.add_argument("--title", default="", help="配合 local：任务标题")
    args = ap.parse_args()

    if not TOKEN:
        print("!! 需要 SCRIBE_WORKER_TOKEN", file=sys.stderr)
        return 2
    if args.local:
        return run_local(Path(args.local).expanduser(), args.title)

    log(f"worker 启动，服务器 {SERVER}，id={WORKER_ID}，版本 {WORKER_VERSION}")
    flush_spool()
    while True:
        try:
            data = _req("GET", "/api/worker/next", timeout=60)
        except Exception as e:  # noqa: BLE001
            log(f"取任务失败：{e}")
            if args.once:
                return 1
            # 尽快重新轮询：万一 /next 的响应丢了（任务其实已被领取），
            # 下一次轮询能在短确认租约过期后立刻把任务拿回来
            time.sleep(min(POLL_SECONDS, 1.0))
            continue
        job = data.get("job")
        if not job:
            if args.once:
                log("没有待处理任务")
                return 0
            time.sleep(POLL_SECONDS)
            continue
        handle_job(job, data.get("gemini") or {}, data.get("lease_seconds") or 300,
                   data.get("cancel_check_seconds") or 5, attempt=job.get("attempts"))
        if args.once:
            return 0


if __name__ == "__main__":
    sys.exit(main())
