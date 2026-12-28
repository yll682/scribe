#!/usr/bin/env python3
"""Scribe — 自用音视频转写 + 总结平台（服务端）。

职责：
  - 接收上传的音视频文件，存成任务（文件只在转写完成前保留）
  - 提供网页界面 + 简单的 HTTP API
  - 用 OpenAI 兼容 / Anthropic 兼容接口做总结（国内直连即可）
  - 给 worker 提供领任务 / 交结果的接口（worker 在能访问 Google 的机器上跑）

只用标准库。启动：
    SCRIBE_PASSWORD=xxx python3 server.py --port 8787
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import shutil
import sqlite3
import sys
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import providers  # noqa: E402

DATA_DIR = Path(os.environ.get("SCRIBE_DATA") or (HERE / "data")).resolve()
UPLOAD_DIR = DATA_DIR / "uploads"
DB_PATH = DATA_DIR / "scribe.db"
WEB_DIR = HERE / "web"

MAX_UPLOAD_BYTES = int(os.environ.get("SCRIBE_MAX_UPLOAD_MB", "4096")) * 1024 * 1024

DEFAULT_CONFIG = {
    "gemini": {
        "api_key": "",
        "model": "gemini-2.5-flash",
        "base_url": "",
        "prompt": (
            "请把这段音视频完整转写成文字稿。要求：\n"
            "1. 逐字转写，不要概括、不要省略、不要改写；\n"
            "2. 保留说话人区分（能分辨时用「说话人1：」开头），保留语气词；\n"
            "3. 按自然段落分段，必要时加时间戳；\n"
            "4. 只输出文字稿本身，不要任何解释或前后缀。"
        ),
        "chunk_seconds": 1800,
        "split_at_silence": True,
        "silence_db": -35.0,
        "silence_min": 0.35,
        "context_chars": 300,
        "api_style": "auto",
        "max_inline_mb": 15,
    },
    "summary": {
        "format": "openai",          # openai | anthropic
        "base_url": "https://api.deepseek.com/v1",
        "api_key": "",
        "model": "deepseek-chat",
        "max_tokens": 4096,
        "system_prompt": "你是一个严谨的会议/内容纪要助手。只依据用户提供的文字稿作答，不要编造文字稿里没有的信息。",
        "user_prompt": (
            "下面是一段音视频的文字稿，请输出中文总结：\n"
            "1. 一句话概括；\n"
            "2. 要点清单（分条，保留关键数字、人名、结论）；\n"
            "3. 待办/决定（如果有）。\n\n"
            "文字稿：\n{transcript}"
        ),
        "auto": True,
    },
    "worker_token": "",
    "delete_after_transcribe": True,
    "keep_days": 30,
    "lease_seconds": 300,
    "cancel_check_seconds": 5,
}

_lock = threading.RLock()
_db_local = threading.local()


def db():
    conn = getattr(_db_local, "conn", None)
    if conn is None:
        conn = sqlite3.connect(DB_PATH, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        _db_local.conn = conn
    return conn


def init_db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    with _lock:
        c = db()
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                filename TEXT,
                mime TEXT,
                size INTEGER DEFAULT 0,
                status TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                transcript TEXT,
                transcript_meta TEXT,
                summary TEXT,
                summary_meta TEXT,
                error TEXT,
                file_path TEXT,
                file_deleted INTEGER DEFAULT 0,
                lease_until REAL DEFAULT 0,
                worker_id TEXT,
                attempts INTEGER DEFAULT 0,
                heartbeat REAL DEFAULT 0,
                worker_version TEXT
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS job_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                ts REAL NOT NULL,
                level TEXT DEFAULT 'info',
                msg TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_job_logs_job ON job_logs(job_id, id);
            """
        )
        c.commit()
        cols = {r[1] for r in c.execute("PRAGMA table_info(jobs)").fetchall()}
        for name, decl in (("lease_until", "REAL DEFAULT 0"), ("worker_id", "TEXT"),
                           ("attempts", "INTEGER DEFAULT 0"), ("heartbeat", "REAL DEFAULT 0"),
                           ("worker_version", "TEXT")):
            if name not in cols:
                c.execute(f"ALTER TABLE jobs ADD COLUMN {name} {decl}")
        c.commit()
        row = c.execute("SELECT value FROM settings WHERE key='config'").fetchone()
        if not row:
            cfg = json.loads(json.dumps(DEFAULT_CONFIG))
            cfg["worker_token"] = secrets.token_urlsafe(24)
            c.execute("INSERT INTO settings(key,value) VALUES('config',?)", (json.dumps(cfg),))
            c.commit()


def load_config():
    row = db().execute("SELECT value FROM settings WHERE key='config'").fetchone()
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if row:
        stored = json.loads(row["value"])
        for k, v in stored.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    return cfg


def save_config(cfg):
    with _lock:
        db().execute(
            "INSERT INTO settings(key,value) VALUES('config',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(cfg),),
        )
        db().commit()


def public_config(cfg):
    """给前端看的配置：密钥只回显是否已设置 + 末四位。"""
    def mask(s):
        if not s:
            return ""
        return "••••" + s[-4:] if len(s) > 8 else "••••"

    out = json.loads(json.dumps(cfg))
    out["gemini"]["api_key_set"] = bool(cfg["gemini"].get("api_key"))
    out["gemini"]["api_key"] = mask(cfg["gemini"].get("api_key", ""))
    out["summary"]["api_key_set"] = bool(cfg["summary"].get("api_key"))
    out["summary"]["api_key"] = mask(cfg["summary"].get("api_key", ""))
    out["worker_token_set"] = bool(cfg.get("worker_token"))
    out["lease_seconds"] = int(cfg.get("lease_seconds") or 300)
    out["cancel_check_seconds"] = int(cfg.get("cancel_check_seconds") or 5)
    out["worker_token"] = cfg.get("worker_token", "")
    return out


def merge_config(cfg, incoming):
    """把前端提交的配置合并进来；掩码值（••••xxxx）表示不改。"""
    def merge(dst, src):
        for k, v in (src or {}).items():
            if k in ("api_key_set", "worker_token_set"):
                continue
            if isinstance(v, dict) and isinstance(dst.get(k), dict):
                merge(dst[k], v)
            elif isinstance(v, str) and v.startswith("••••"):
                continue
            else:
                dst[k] = v

    merge(cfg, incoming)
    return cfg


# ---------------------------------------------------------------- 任务操作


def job_row_to_dict(row, with_text=True):
    d = {
        "id": row["id"],
        "title": row["title"],
        "filename": row["filename"],
        "mime": row["mime"],
        "size": row["size"],
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "error": row["error"],
        "file_deleted": bool(row["file_deleted"]),
        "attempts": row["attempts"] or 0,
        "lease_expired": bool(row["status"] == "transcribing" and (row["lease_until"] or 0) < time.time()),
        "has_transcript": bool(row["transcript"]),
        "has_summary": bool(row["summary"]),
        "last_log_at": last_log_ts(row["id"]),
        "heartbeat": row["heartbeat"] or 0,
        "worker_id": row["worker_id"] or "",
        "worker_version": row["worker_version"] or "",
    }
    if with_text:
        d["transcript"] = row["transcript"] or ""
        d["summary"] = row["summary"] or ""
        d["transcript_meta"] = json.loads(row["transcript_meta"]) if row["transcript_meta"] else None
        d["summary_meta"] = json.loads(row["summary_meta"]) if row["summary_meta"] else None
    return d


def create_job(title, filename=None, mime=None, size=0, file_path=None, transcript=None, status="uploaded"):
    jid = uuid.uuid4().hex[:12]
    now = time.time()
    with _lock:
        db().execute(
            "INSERT INTO jobs(id,title,filename,mime,size,status,created_at,updated_at,file_path,transcript) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (jid, title, filename, mime, size, status, now, now, file_path, transcript),
        )
        db().commit()
    return jid


def get_job(jid):
    return db().execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()


def update_job(jid, **fields):
    fields["updated_at"] = time.time()
    cols = ", ".join(f"{k}=?" for k in fields)
    with _lock:
        db().execute(f"UPDATE jobs SET {cols} WHERE id=?", (*fields.values(), jid))
        db().commit()


def add_logs(jid, entries):
    """worker 推来的日志条目：[{ts, msg, level?}]，最多保留最近 2000 条。"""
    if not entries:
        return 0
    now = time.time()
    rows = []
    for e in entries[:200]:
        if not isinstance(e, dict):
            continue
        msg = str(e.get("msg") or "").strip()
        if not msg:
            continue
        rows.append((jid, float(e.get("ts") or now), str(e.get("level") or "info")[:16], msg[:2000]))
    if not rows:
        return 0
    with _lock:
        db().executemany("INSERT INTO job_logs(job_id,ts,level,msg) VALUES(?,?,?,?)", rows)
        db().execute(
            "DELETE FROM job_logs WHERE job_id=? AND id NOT IN "
            "(SELECT id FROM job_logs WHERE job_id=? ORDER BY id DESC LIMIT 2000)",
            (jid, jid),
        )
        db().commit()
    return len(rows)


def get_logs(jid, after=0, limit=500):
    rows = db().execute(
        "SELECT id, ts, level, msg FROM job_logs WHERE job_id=? AND id>? ORDER BY id LIMIT ?",
        (jid, int(after or 0), int(limit)),
    ).fetchall()
    return [{"id": r["id"], "ts": r["ts"], "level": r["level"], "msg": r["msg"]} for r in rows]


def last_log_ts(jid):
    row = db().execute("SELECT MAX(ts) AS t FROM job_logs WHERE job_id=?", (jid,)).fetchone()
    return row["t"] if row and row["t"] else None


# ---------------------------------------------------------------- 租约

# 领取后等 worker 第一次活动的宽限期（秒）。v1.4+ 的 worker 拿到任务会立刻发一次心跳，
# 所以先给一个短租约：万一 /next 的响应没送到 worker（反代丢响应 / worker 超时），
# 任务最多 30 秒就能被重新领取，而不是白等一整个 lease_seconds。
ACK_SECONDS = 30.0


def _lease_seconds(cfg=None):
    cfg = cfg or load_config()
    return float(cfg.get("lease_seconds") or 300)


def _worker_version_float(wver):
    """把 X-Worker-Version 解析成 float；缺失或解析失败按旧版（0.0）处理。"""
    try:
        return float(str(wver).strip())
    except (TypeError, ValueError):
        return 0.0


def _is_stale_holder(row, worker_id=None, attempt=None):
    """调用方是不是已经不是这个任务的持有者了。

    worker_id 对不上，或者任务已经被领取了更多次（attempts > 调用方的 attempt），
    都说明任务被别的 worker 重新领取了。
    """
    if row["status"] != "transcribing":
        return False
    cur_wid = row["worker_id"] or ""
    if worker_id and cur_wid and worker_id != cur_wid:
        return True
    if attempt is not None:
        try:
            if int(row["attempts"] or 0) > int(attempt):
                return True
        except (TypeError, ValueError):
            pass
    return False


def _touch_lease(jid, worker_id=None, attempt=None):
    """worker 的任何活动（心跳 / 推日志 / 查状态）都顺手续租。

    任务还在 transcribing 且调用方仍是持有者时，刷新 lease_until 与 heartbeat。
    返回 (row, stale)：row 为 None 表示任务不存在。
    """
    now = time.time()
    lease = _lease_seconds()
    with _lock:
        row = get_job(jid)
        if not row:
            return None, False
        stale = _is_stale_holder(row, worker_id, attempt)
        if row["status"] == "transcribing" and not stale:
            db().execute(
                "UPDATE jobs SET lease_until=?, heartbeat=?, updated_at=? WHERE id=?",
                (now + lease, now, now, jid),
            )
            db().commit()
            row = get_job(jid)
    return row, stale


def lease_payload(row, stale, lease=None):
    """心跳 / 日志 / 状态接口统一带的租约信息。"""
    return {
        "attempts": int(row["attempts"] or 0),
        "worker_id": row["worker_id"] or "",
        "lease_seconds": float(lease if lease is not None else _lease_seconds()),
        "stale": bool(stale),
    }


def delete_job(jid):
    row = get_job(jid)
    if not row:
        return False
    if row["file_path"]:
        try:
            os.unlink(row["file_path"])
        except OSError:
            pass
    with _lock:
        db().execute("DELETE FROM jobs WHERE id=?", (jid,))
        db().execute("DELETE FROM job_logs WHERE job_id=?", (jid,))
        db().commit()
    return True


def cleanup_old():
    cfg = load_config()
    days = float(cfg.get("keep_days") or 30)
    cutoff = time.time() - days * 86400
    rows = db().execute("SELECT id FROM jobs WHERE created_at < ?", (cutoff,)).fetchall()
    for r in rows:
        delete_job(r["id"])


# ---------------------------------------------------------------- 总结


def run_summary(jid, cfg=None):
    cfg = cfg or load_config()
    row = get_job(jid)
    if not row:
        raise RuntimeError("任务不存在")
    transcript = row["transcript"] or ""
    if not transcript.strip():
        raise RuntimeError("还没有文字稿，无法总结")
    s = cfg["summary"]
    if not s.get("api_key") or not s.get("model"):
        raise RuntimeError("总结模型未配置（缺少 API Key 或模型名）")
    update_job(jid, status="summarizing", error=None)
    try:
        user_prompt = (s.get("user_prompt") or "{transcript}").replace("{transcript}", transcript)
        text, meta = providers.summarize_once(
            {"format": s.get("format"), "base_url": s.get("base_url"),
             "api_key": s.get("api_key"), "model": s.get("model")},
            s.get("system_prompt") or "", user_prompt,
            max_tokens=int(s.get("max_tokens") or 4096),
        )
        update_job(jid, summary=text, summary_meta=json.dumps(meta, ensure_ascii=False), status="done", error=None)
        return text
    except Exception as e:  # noqa: BLE001
        update_job(jid, status="transcribed", error=f"总结失败：{e}")
        raise


def maybe_auto_summarize(jid):
    cfg = load_config()
    s = cfg["summary"]
    if s.get("auto") and s.get("api_key") and s.get("model"):
        try:
            run_summary(jid, cfg)
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- multipart 解析


class UploadTooLarge(Exception):
    pass


def parse_multipart_stream(rfile, content_length, boundary, dest_dir, max_bytes):
    """流式解析 multipart/form-data，文件落盘，普通字段进内存。

    返回 (fields: dict[str,str], files: list[dict])。
    """
    delim = b"--" + boundary.encode("latin-1")
    fields = {}
    files = []
    remaining = content_length
    buf = b""

    def read_more(n=65536):
        nonlocal remaining, buf
        if remaining <= 0:
            return False
        chunk = rfile.read(min(n, remaining))
        if not chunk:
            remaining = 0
            return False
        remaining -= len(chunk)
        buf += chunk
        return True

    def read_line():
        nonlocal buf
        while b"\r\n" not in buf:
            if not read_more():
                line, buf = buf, b""
                return line
        line, _, buf = buf.partition(b"\r\n")
        return line

    # 先找到第一个 boundary
    while delim not in buf:
        if not read_more():
            raise ValueError("multipart 格式错误：找不到 boundary")
    _, _, buf = buf.partition(delim)

    while True:
        # 读完 boundary 后的行（可能是 -- 结束，或 \r\n 继续）
        if buf.startswith(b"--"):
            break
        if not buf and not read_more():
            break
        if buf.startswith(b"\r\n"):
            buf = buf[2:]
        elif len(buf) < 2 and read_more():
            continue
        else:
            # 可能还没读够
            if not buf.startswith(b"\r\n") and read_more():
                continue

        headers = {}
        while True:
            line = read_line()
            if line == b"":
                break
            k, _, v = line.decode("utf-8", "replace").partition(":")
            headers[k.strip().lower()] = v.strip()

        disp = headers.get("content-disposition", "")
        name_m = re.search(r'name="([^"]*)"', disp)
        file_m = re.search(r'filename="([^"]*)"', disp)
        field_name = name_m.group(1) if name_m else ""
        filename = file_m.group(1) if file_m else None

        if filename is not None:
            safe = re.sub(r"[^\w.\-\u4e00-\u9fff]+", "_", filename).strip("_") or "upload.bin"
            out_path = dest_dir / f"{uuid.uuid4().hex[:8]}_{safe}"
            fh = open(out_path, "wb")
            total = 0
            try:
                while True:
                    idx = buf.find(delim)
                    if idx >= 0:
                        # 写入 delim 之前的内容（去掉结尾的 \r\n）
                        data = buf[:idx]
                        if data.endswith(b"\r\n"):
                            data = data[:-2]
                        fh.write(data)
                        total += len(data)
                        buf = buf[idx + len(delim):]
                        break
                    # 保留末尾 len(delim)+2 字节以防 delim 跨块
                    keep = len(delim) + 2
                    if len(buf) > keep:
                        fh.write(buf[:-keep])
                        total += len(buf) - keep
                        buf = buf[-keep:]
                    if total > max_bytes:
                        raise UploadTooLarge("文件超过大小上限")
                    if not read_more():
                        raise ValueError("multipart 提前结束")
            finally:
                fh.close()
            files.append({
                "field": field_name, "filename": filename, "path": str(out_path),
                "size": total, "content_type": headers.get("content-type", ""),
            })
        else:
            # 普通字段
            chunks = []
            while True:
                idx = buf.find(delim)
                if idx >= 0:
                    data = buf[:idx]
                    if data.endswith(b"\r\n"):
                        data = data[:-2]
                    chunks.append(data)
                    buf = buf[idx + len(delim):]
                    break
                keep = len(delim) + 2
                if len(buf) > keep:
                    chunks.append(buf[:-keep])
                    buf = buf[-keep:]
                if not read_more():
                    raise ValueError("multipart 提前结束")
            fields[field_name] = b"".join(chunks).decode("utf-8", "replace")

    return fields, files


# ---------------------------------------------------------------- HTTP


class Handler(BaseHTTPRequestHandler):
    server_version = "Scribe/1.0"
    protocol_version = "HTTP/1.1"

    # ---- 工具

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    def _send(self, code, body=b"", ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.close_connection = True
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        raw = self.rfile.read(n)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _cookie(self, name):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return None

    def _authed(self):
        tok = self._cookie("scribe_sid")
        if not tok:
            return False
        row = db().execute("SELECT token FROM sessions WHERE token=?", (tok,)).fetchone()
        return bool(row)

    def _worker_authed(self):
        cfg = load_config()
        tok = self.headers.get("X-Worker-Token") or ""
        if not tok:
            auth = self.headers.get("Authorization") or ""
            if auth.lower().startswith("bearer "):
                tok = auth[7:].strip()
        return bool(cfg.get("worker_token")) and hmac.compare_digest(tok, cfg["worker_token"])

    def _require_auth(self):
        if not self._authed():
            self._send(401, {"error": "未登录"})
            return False
        return True

    def _worker_holder(self, qs=None):
        """调用方自报的身份：worker id + 这是它第几次领取（attempt）。

        attempt 可以放在查询参数 ?attempt=N，也可以放在请求头 X-Worker-Attempt。
        """
        wid = self.headers.get("X-Worker-Id") or ""
        raw = None
        if qs:
            raw = (qs.get("attempt") or [None])[0]
        if raw in (None, ""):
            raw = self.headers.get("X-Worker-Attempt")
        attempt = None
        if raw not in (None, ""):
            try:
                attempt = int(str(raw).strip())
            except (TypeError, ValueError):
                attempt = None
        return wid, attempt

    def _worker_heartbeat(self, jid, qs=None):
        """心跳：续租 + 告诉 worker 它是不是已经丢了任务。"""
        wid, attempt = self._worker_holder(qs)
        row, stale = _touch_lease(jid, wid, attempt)
        if not row:
            return self._send(404, {"error": "任务不存在"})
        cfg = load_config()
        lease = float(cfg.get("lease_seconds") or 300)
        if row["status"] != "transcribing":
            return self._send(409, {"error": f"任务状态已变为 {row['status']}",
                                    "status": row["status"],
                                    "cancelled": row["status"] == "cancelled",
                                    **lease_payload(row, stale, lease)})
        now = time.time()
        # 旧版 worker 不会推日志：服务端在心跳时补一条，保证页面不是「暂无日志」
        # （已经丢了任务的旧 worker 不再补，免得页面显示「心跳正常」误导）
        last = last_log_ts(jid)
        if not stale and (last is None or now - last > 60):
            add_logs(jid, [{"ts": now, "msg": "worker 心跳正常，正在处理（worker 未上报详细日志，可能是旧版本）"}])
        return self._send(200, {"ok": True, "lease_until": now + lease,
                                **lease_payload(row, stale, lease)})

    # ---- 路由

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            return self._serve_static("index.html")
        if path.startswith("/static/"):
            return self._serve_static(path[len("/static/"):])
        if path == "/api/session":
            return self._send(200, {"authed": self._authed(), "need_password": True})
        if path == "/api/jobs":
            if not self._require_auth():
                return
            rows = db().execute("SELECT * FROM jobs ORDER BY created_at DESC LIMIT 200").fetchall()
            return self._send(200, {"jobs": [job_row_to_dict(r, with_text=False) for r in rows]})
        m = re.fullmatch(r"/api/jobs/([0-9a-f]+)", path)
        if m:
            if not self._require_auth():
                return
            row = get_job(m.group(1))
            if not row:
                return self._send(404, {"error": "任务不存在"})
            return self._send(200, job_row_to_dict(row))
        m = re.fullmatch(r"/api/jobs/([0-9a-f]+)/file", path)
        if m:
            if not self._require_auth():
                return
            return self._serve_job_file(m.group(1), download="dl" in qs)
        m = re.fullmatch(r"/api/jobs/([0-9a-f]+)/logs", path)
        if m:
            if not self._require_auth():
                return
            jid = m.group(1)
            if not get_job(jid):
                return self._send(404, {"error": "任务不存在"})
            after = int((qs.get("after") or ["0"])[0] or 0)
            return self._send(200, {"logs": get_logs(jid, after)})
        m = re.fullmatch(r"/api/jobs/([0-9a-f]+)/export", path)
        if m:
            if not self._require_auth():
                return
            return self._export_job(m.group(1), qs.get("kind", ["all"])[0])
        if path == "/api/settings":
            if not self._require_auth():
                return
            return self._send(200, public_config(load_config()))

        # ---- worker 接口
        if path == "/api/worker/next":
            if not self._worker_authed():
                return self._send(401, {"error": "worker token 无效"})
            return self._worker_next()
        m = re.fullmatch(r"/api/worker/file/([0-9a-f]+)", path)
        if m:
            if not self._worker_authed():
                return self._send(401, {"error": "worker token 无效"})
            return self._serve_job_file(m.group(1), download=True)
        m = re.fullmatch(r"/api/worker/([0-9a-f]+)/status", path)
        if m:
            if not self._worker_authed():
                return self._send(401, {"error": "worker token 无效"})
            wid, attempt = self._worker_holder(qs)
            row, stale = _touch_lease(m.group(1), wid, attempt)
            if not row:
                return self._send(404, {"error": "任务不存在"})
            return self._send(200, {"status": row["status"], "cancelled": row["status"] == "cancelled",
                                    **lease_payload(row, stale)})
        m = re.fullmatch(r"/api/worker/([0-9a-f]+)/heartbeat", path)
        if m:
            if not self._worker_authed():
                return self._send(401, {"error": "worker token 无效"})
            return self._worker_heartbeat(m.group(1), qs)

        return self._send(404, {"error": "not found"})

    def do_HEAD(self):
        return self.do_GET()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/api/login":
            body = self._json_body()
            pw = os.environ.get("SCRIBE_PASSWORD") or ""
            if not pw:
                return self._send(500, {"error": "服务端未设置 SCRIBE_PASSWORD"})
            if not hmac.compare_digest(str(body.get("password") or ""), pw):
                return self._send(401, {"error": "密码不对"})
            tok = secrets.token_urlsafe(32)
            with _lock:
                db().execute("INSERT INTO sessions(token,created_at) VALUES(?,?)", (tok, time.time()))
                db().commit()
            return self._send(200, {"ok": True}, extra={
                "Set-Cookie": f"scribe_sid={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000"
            })

        if path == "/api/logout":
            tok = self._cookie("scribe_sid")
            if tok:
                with _lock:
                    db().execute("DELETE FROM sessions WHERE token=?", (tok,))
                    db().commit()
            return self._send(200, {"ok": True}, extra={"Set-Cookie": "scribe_sid=; Path=/; Max-Age=0"})

        if path == "/api/jobs":
            if not self._require_auth():
                return
            return self._handle_upload()

        if path == "/api/jobs/text":
            if not self._require_auth():
                return
            body = self._json_body()
            text = (body.get("text") or "").strip()
            if not text:
                return self._send(400, {"error": "文字稿为空"})
            title = (body.get("title") or "").strip() or "粘贴的文字稿"
            jid = create_job(title, transcript=text, status="transcribed")
            if body.get("summarize", True):
                threading.Thread(target=maybe_auto_summarize, args=(jid,), daemon=True).start()
            return self._send(200, {"id": jid})

        m = re.fullmatch(r"/api/jobs/([0-9a-f]+)/summarize", path)
        if m:
            if not self._require_auth():
                return
            jid = m.group(1)
            if not get_job(jid):
                return self._send(404, {"error": "任务不存在"})
            body = self._json_body()
            cfg = load_config()
            if body.get("format"):
                cfg["summary"]["format"] = body["format"]
            if body.get("model"):
                cfg["summary"]["model"] = body["model"]
            if body.get("base_url"):
                cfg["summary"]["base_url"] = body["base_url"]
            if body.get("api_key"):
                cfg["summary"]["api_key"] = body["api_key"]
            if body.get("system_prompt") is not None:
                cfg["summary"]["system_prompt"] = body["system_prompt"]
            if body.get("user_prompt") is not None:
                cfg["summary"]["user_prompt"] = body["user_prompt"]
            try:
                text = run_summary(jid, cfg)
                return self._send(200, {"summary": text})
            except Exception as e:  # noqa: BLE001
                return self._send(502, {"error": str(e)})

        m = re.fullmatch(r"/api/jobs/([0-9a-f]+)/cancel", path)
        if m:
            if not self._require_auth():
                return
            jid = m.group(1)
            row = get_job(jid)
            if not row:
                return self._send(404, {"error": "任务不存在"})
            if row["status"] in ("done", "failed", "cancelled"):
                return self._send(200, {"ok": True, "status": row["status"]})
            update_job(jid, status="cancelled", lease_until=0,
                       error=row["error"] or "已手动取消")
            add_logs(jid, [{"ts": time.time(), "msg": "任务已被手动取消"}])
            return self._send(200, {"ok": True, "status": "cancelled"})

        m = re.fullmatch(r"/api/jobs/([0-9a-f]+)/retry", path)
        if m:
            if not self._require_auth():
                return
            jid = m.group(1)
            row = get_job(jid)
            if not row:
                return self._send(404, {"error": "任务不存在"})
            if row["file_deleted"] or not row["file_path"] or not os.path.exists(row["file_path"]):
                return self._send(400, {"error": "原始文件已删除，无法重新转写"})
            update_job(jid, status="uploaded", error=None, lease_until=0)
            return self._send(200, {"ok": True})

        if path == "/api/settings":
            if not self._require_auth():
                return
            body = self._json_body()
            cfg = merge_config(load_config(), body)
            save_config(cfg)
            return self._send(200, public_config(cfg))

        if path == "/api/worker/rotate":
            if not self._require_auth():
                return
            cfg = load_config()
            cfg["worker_token"] = secrets.token_urlsafe(24)
            save_config(cfg)
            return self._send(200, {"worker_token": cfg["worker_token"]})

        # ---- worker 交结果
        if path == "/api/worker/import":
            if not self._worker_authed():
                return self._send(401, {"error": "worker token 无效"})
            body = self._json_body()
            transcript = (body.get("transcript") or "").strip()
            if not transcript:
                return self._send(400, {"error": "transcript 为空"})
            title = (body.get("title") or "").strip() or "本地转写"
            jid = create_job(title, transcript=transcript, status="transcribed",
                             filename=body.get("filename"), size=int(body.get("size") or 0))
            update_job(jid, file_deleted=1, transcript_meta=json.dumps(body.get("meta") or {}, ensure_ascii=False))
            threading.Thread(target=maybe_auto_summarize, args=(jid,), daemon=True).start()
            return self._send(200, {"id": jid})

        m = re.fullmatch(r"/api/worker/([0-9a-f]+)/log", path)
        if m:
            if not self._worker_authed():
                return self._send(401, {"error": "worker token 无效"})
            jid = m.group(1)
            wid, attempt = self._worker_holder(qs)
            row, stale = _touch_lease(jid, wid, attempt)
            if not row:
                return self._send(404, {"error": "任务不存在"})
            body = self._json_body()
            # 已经丢了任务的 worker 推来的日志不再收（页面会混进旧进程的进度）
            n = 0 if stale else add_logs(jid, body.get("entries") or [])
            return self._send(200, {"ok": True, "added": n, **lease_payload(row, stale)})
        m = re.fullmatch(r"/api/worker/([0-9a-f]+)/status", path)
        if m:
            if not self._worker_authed():
                return self._send(401, {"error": "worker token 无效"})
            jid = m.group(1)
            wid, attempt = self._worker_holder(qs)
            row, stale = _touch_lease(jid, wid, attempt)
            if not row:
                return self._send(404, {"error": "任务不存在"})
            return self._send(200, {"status": row["status"], "cancelled": row["status"] == "cancelled",
                                    **lease_payload(row, stale)})
        m = re.fullmatch(r"/api/worker/([0-9a-f]+)/heartbeat", path)
        if m:
            if not self._worker_authed():
                return self._send(401, {"error": "worker token 无效"})
            return self._worker_heartbeat(m.group(1), qs)

        m = re.fullmatch(r"/api/worker/([0-9a-f]+)/result", path)
        if m:
            if not self._worker_authed():
                return self._send(401, {"error": "worker token 无效"})
            jid = m.group(1)
            row = get_job(jid)
            if not row:
                return self._send(404, {"error": "任务不存在"})
            if row["status"] == "cancelled":
                return self._send(409, {"error": "任务已取消，结果不再接收", "cancelled": True})
            body = self._json_body()
            transcript = (body.get("transcript") or "").strip()
            if not transcript:
                return self._send(400, {"error": "transcript 为空"})
            update_job(jid, transcript=transcript, status="transcribed",
                       transcript_meta=json.dumps(body.get("meta") or {}, ensure_ascii=False), error=None,
                       lease_until=0)
            add_logs(jid, [{"ts": time.time(), "msg": f"收到文字稿（{len(transcript)} 字）"}])
            cfg = load_config()
            if cfg.get("delete_after_transcribe") and row["file_path"]:
                try:
                    os.unlink(row["file_path"])
                except OSError:
                    pass
                update_job(jid, file_deleted=1, file_path=None)
            threading.Thread(target=maybe_auto_summarize, args=(jid,), daemon=True).start()
            return self._send(200, {"ok": True})

        m = re.fullmatch(r"/api/worker/([0-9a-f]+)/fail", path)
        if m:
            if not self._worker_authed():
                return self._send(401, {"error": "worker token 无效"})
            jid = m.group(1)
            if not get_job(jid):
                return self._send(404, {"error": "任务不存在"})
            body = self._json_body()
            err = (body.get("error") or "worker 报告失败")[:2000]
            update_job(jid, status="failed", error=err, lease_until=0)
            add_logs(jid, [{"ts": time.time(), "msg": f"worker 报告失败：{err[:300]}"}])
            return self._send(200, {"ok": True})

        return self._send(404, {"error": "not found"})

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        m = re.fullmatch(r"/api/jobs/([0-9a-f]+)", parsed.path)
        if m:
            if not self._require_auth():
                return
            if not delete_job(m.group(1)):
                return self._send(404, {"error": "任务不存在"})
            return self._send(200, {"ok": True})
        return self._send(404, {"error": "not found"})

    # ---- 具体处理

    def _serve_static(self, rel):
        rel = rel.lstrip("/")
        if ".." in rel:
            return self._send(400, {"error": "bad path"})
        p = (WEB_DIR / rel).resolve()
        if not str(p).startswith(str(WEB_DIR.resolve())) or not p.is_file():
            return self._send(404, {"error": "not found"})
        ctype = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        self._send(200, p.read_bytes(), ctype)

    def _serve_job_file(self, jid, download=False):
        row = get_job(jid)
        if not row:
            return self._send(404, {"error": "任务不存在"})
        if not row["file_path"] or not os.path.exists(row["file_path"]):
            return self._send(410, {"error": "文件已删除"})
        p = Path(row["file_path"])
        size = p.stat().st_size
        ctype = row["mime"] or "application/octet-stream"
        start, end = 0, size - 1
        status = 200
        rng = self.headers.get("Range") or ""
        m = re.match(r"bytes=(\d*)-(\d*)", rng)
        if m and size > 0:
            if m.group(1):
                start = int(m.group(1))
            if m.group(2):
                end = min(int(m.group(2)), size - 1)
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            status = 206
        length = end - start + 1 if size else 0
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if download:
            fn = urllib.parse.quote(row["filename"] or p.name)
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{fn}")
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        if not length:
            return
        with open(p, "rb") as f:
            f.seek(start)
            left = length
            while left > 0:
                chunk = f.read(min(1024 * 256, left))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                left -= len(chunk)

    def _export_job(self, jid, kind):
        row = get_job(jid)
        if not row:
            return self._send(404, {"error": "任务不存在"})
        parts = []
        if kind in ("all", "transcript") and row["transcript"]:
            parts.append("# 文字稿\n\n" + row["transcript"])
        if kind in ("all", "summary") and row["summary"]:
            parts.append("# 总结\n\n" + row["summary"])
        text = "\n\n---\n\n".join(parts) or "（空）"
        fn = urllib.parse.quote(f"{row['title']}.md")
        self._send(200, text, "text/markdown; charset=utf-8",
                   extra={"Content-Disposition": f"attachment; filename*=UTF-8''{fn}"})

    def _handle_upload(self):
        ctype = self.headers.get("Content-Type") or ""
        if "multipart/form-data" not in ctype:
            return self._send(400, {"error": "需要 multipart/form-data"})
        m = re.search(r'boundary="?([^";]+)"?', ctype)
        if not m:
            return self._send(400, {"error": "缺少 boundary"})
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return self._send(400, {"error": "空请求"})
        if length > MAX_UPLOAD_BYTES:
            return self._send(413, {"error": f"文件超过上限 {MAX_UPLOAD_BYTES // 1024 // 1024} MB"})
        try:
            fields, files = parse_multipart_stream(self.rfile, length, m.group(1), UPLOAD_DIR, MAX_UPLOAD_BYTES)
        except UploadTooLarge as e:
            return self._send(413, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            return self._send(400, {"error": f"上传解析失败：{e}"})
        if not files:
            return self._send(400, {"error": "没有收到文件"})
        f = files[0]
        title = (fields.get("title") or "").strip() or Path(f["filename"]).stem
        mime = f["content_type"] or mimetypes.guess_type(f["filename"])[0] or "application/octet-stream"
        jid = create_job(title, filename=f["filename"], mime=mime, size=f["size"],
                         file_path=f["path"], status="uploaded")
        return self._send(200, {"id": jid})

    def _worker_next(self):
        cfg = load_config()
        lease = float(cfg.get("lease_seconds") or 300)
        now = time.time()
        with _lock:
            # 待转写的，或者「转写中但租约已过期」（worker 掉线/断网）的任务
            row = db().execute(
                "SELECT * FROM jobs WHERE status='uploaded' "
                "OR (status='transcribing' AND lease_until < ?) "
                "ORDER BY created_at LIMIT 1", (now,)
            ).fetchone()
            if not row:
                return self._send(200, {"job": None})
            wid = self.headers.get("X-Worker-Id") or "worker"
            wver = self.headers.get("X-Worker-Version") or ""
            reclaimed = row["status"] == "transcribing"
            prev_wid = row["worker_id"] or ""
            prev_heartbeat = row["heartbeat"] or 0
            # v1.4+ 的 worker 拿到任务会立刻确认一次（/heartbeat 或 /log），所以先给短租约；
            # 旧版 worker 不推日志、心跳间隔是 lease/3，给短租约会把它误回收。
            if _worker_version_float(wver) >= 1.4:
                lease_until = now + min(lease, ACK_SECONDS)
            else:
                lease_until = now + lease
            db().execute(
                "UPDATE jobs SET status='transcribing', updated_at=?, lease_until=?, "
                "worker_id=?, attempts=COALESCE(attempts,0)+1, heartbeat=?, worker_version=? "
                "WHERE id=?",
                (now, lease_until, wid, 0, wver, row["id"]),
            )
            db().commit()
            row = get_job(row["id"])
        if reclaimed:
            if not prev_heartbeat:
                add_logs(row["id"], [{"ts": now, "msg":
                    f"上一次领取（{prev_wid or '未知'}）后没有收到 worker 的任何请求"
                    "（领取响应可能没送到 worker），任务已重新领取"}])
            else:
                add_logs(row["id"], [{"ts": now, "msg":
                    f"上一次领取（{prev_wid or '未知'}）的租约已过期，任务被重新领取"
                    "（worker 掉线，或心跳请求没送到服务端）"}])
        add_logs(row["id"], [{"ts": now, "msg": f"worker 已领取任务（{wid}{'，v' + wver if wver else ''}，第 {row['attempts']} 次）"}])
        cfg = load_config()
        g = cfg["gemini"]
        job = {
            "id": row["id"],
            "title": row["title"],
            "filename": row["filename"],
            "mime": row["mime"],
            "size": row["size"],
            "file_url": f"/api/worker/file/{row['id']}",
            "attempts": int(row["attempts"] or 0),
        }
        return self._send(200, {
            "job": job,
            "lease_seconds": lease,
            "cancel_check_seconds": int(cfg.get("cancel_check_seconds") or 5),
            "gemini": {
                "api_key": g.get("api_key", ""),
                "model": g.get("model", "gemini-2.5-flash"),
                "base_url": g.get("base_url", ""),
                "prompt": g.get("prompt", ""),
                "chunk_seconds": int(g.get("chunk_seconds") or 1800),
                "split_at_silence": bool(g.get("split_at_silence", True)),
                "silence_db": float(g.get("silence_db") or -35.0),
                "silence_min": float(g.get("silence_min") or 0.35),
                "context_chars": int(g.get("context_chars") or 300),
                "api_style": g.get("api_style") or "auto",
                "max_inline_mb": float(g.get("max_inline_mb") or 15),
            },
        })


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=os.environ.get("SCRIBE_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("SCRIBE_PORT", "8787")))
    args = ap.parse_args()

    init_db()
    cleanup_old()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.daemon_threads = True
    print(f"Scribe 已启动: http://{args.host}:{args.port}", flush=True)
    if not os.environ.get("SCRIBE_PASSWORD"):
        print("!! 未设置 SCRIBE_PASSWORD，无法登录", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
