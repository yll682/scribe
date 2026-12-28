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
import json
import mimetypes
import os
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
SPOOL_DIR = Path(os.environ.get("SCRIBE_SPOOL")
                 or Path(os.environ.get("SCRIBE_WORK_TMP") or tempfile.gettempdir()) / "scribe-spool")


def log(msg):
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def _req(method, path, data=None, headers=None, timeout=120):
    url = SERVER + path
    h = {"X-Worker-Token": TOKEN, "X-Worker-Id": WORKER_ID}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            return json.loads(body.decode("utf-8")) if body else {}
    except urllib.error.HTTPError as e:
        detail = e.read(2000).decode("utf-8", "replace")
        raise RuntimeError(f"{method} {path} -> HTTP {e.code}: {detail}") from None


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

    def __init__(self, jid, interval=60):
        super().__init__(daemon=True)
        self.jid = jid
        self.interval = interval
        self.stop_evt = threading.Event()

    def run(self):
        while not self.stop_evt.wait(self.interval):
            try:
                _req("POST", f"/api/worker/{self.jid}/heartbeat", timeout=30)
            except Exception as e:  # noqa: BLE001
                log(f"[{self.jid}] 心跳失败（不影响转写）：{e}")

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
                with open(dest, mode) as f:
                    while True:
                        chunk = resp.read(1024 * 256)
                        if not chunk:
                            break
                        f.write(chunk)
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


def split_audio(path, chunk_seconds, out_dir):
    """按 chunk_seconds 切成 m4a 片段（需要 ffmpeg）。返回片段路径列表。"""
    if not shutil.which("ffmpeg"):
        return [path]
    out_dir.mkdir(parents=True, exist_ok=True)
    pattern = str(out_dir / "part_%03d.m4a")
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(path), "-vn",
         "-f", "segment", "-segment_time", str(chunk_seconds),
         "-c:a", "aac", "-b:a", "64k", pattern],
        check=True, timeout=3600,
    )
    parts = sorted(out_dir.glob("part_*.m4a"))
    return parts or [path]


def transcribe_file(path, mime, gemini, work_dir):
    api_key = os.environ.get("GEMINI_API_KEY") or gemini.get("api_key") or ""
    if not api_key:
        raise RuntimeError("没有 Gemini API Key（worker 环境变量或网站设置里都没配）")
    base = os.environ.get("GEMINI_BASE_URL") or gemini.get("base_url") or None
    model = gemini.get("model") or "gemini-2.5-flash"
    prompt = gemini.get("prompt") or "请把这段音视频完整转写成文字稿，只输出文字稿本身。"

    duration = probe_duration(path)
    chunk_seconds = int(gemini.get("chunk_seconds") or 1800)
    parts = [path]
    if duration and duration > chunk_seconds * 1.2:
        parts = split_audio(path, chunk_seconds, work_dir / "chunks")

    texts = []
    metas = []
    for i, part in enumerate(parts):
        part_mime = mime if part == path else "audio/mp4"
        log(f"  片段 {i + 1}/{len(parts)} 上传中（{part.stat().st_size // 1024} KB）")
        info = providers.gemini_upload(str(part), part_mime, api_key,
                                       display_name=f"{path.name}-{i}", base=base, log=log)
        try:
            active = providers.gemini_wait_active(info["name"], api_key, base=base, log=log)
            uri = active.get("uri") or info.get("uri")
            log(f"  片段 {i + 1}/{len(parts)} 转写中…")
            text, meta = providers.gemini_transcribe(
                uri, part_mime, api_key, prompt, model=model, base=base, log=log
            )
            texts.append(text)
            metas.append(meta)
        finally:
            providers.gemini_delete(info["name"], api_key, base=base)
    return "\n\n".join(texts), {"parts": len(parts), "duration": duration, "calls": metas}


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


def handle_job(job, gemini, lease_seconds=300):
    jid = job["id"]
    work_dir = Path(tempfile.mkdtemp(prefix=f"scribe-{jid}-", dir=os.environ.get("SCRIBE_WORK_TMP") or None))
    # 心跳间隔取租约的 1/3，保证租约不会因为心跳太慢而过期
    hb = Heartbeat(jid, interval=max(5.0, min(60.0, float(lease_seconds) / 3)))
    hb.start()
    try:
        log(f"[{jid}] 下载 {job.get('filename')} ({job.get('size')} bytes)")
        path = download_file(job, work_dir)
        mime = job.get("mime") or "application/octet-stream"
        log(f"[{jid}] 转写中（{mime}）…")
        t0 = time.time()
        text, meta = transcribe_file(path, mime, gemini, work_dir)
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
    except Exception as e:  # noqa: BLE001
        log(f"[{jid}] 失败：{e}")
        try:
            _req_retry("POST", f"/api/worker/{jid}/fail",
                       data=json.dumps({"error": str(e)}).encode("utf-8"),
                       headers={"Content-Type": "application/json"}, timeout=60, attempts=5)
        except Exception as e2:  # noqa: BLE001
            log(f"[{jid}] 上报失败也失败了：{e2}")
    finally:
        hb.stop()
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

    log(f"worker 启动，服务器 {SERVER}，id={WORKER_ID}")
    flush_spool()
    while True:
        try:
            data = _req("GET", "/api/worker/next", timeout=60)
        except Exception as e:  # noqa: BLE001
            log(f"取任务失败：{e}")
            if args.once:
                return 1
            time.sleep(POLL_SECONDS)
            continue
        job = data.get("job")
        if not job:
            if args.once:
                log("没有待处理任务")
                return 0
            time.sleep(POLL_SECONDS)
            continue
        handle_job(job, data.get("gemini") or {}, data.get("lease_seconds") or 300)
        if args.once:
            return 0


if __name__ == "__main__":
    sys.exit(main())