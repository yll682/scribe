#!/usr/bin/env python3
"""领取确认（claim ack）测试：v1.4+ worker 领取后先给短租约，拿到任务立刻确认一次。

1. 带 X-Worker-Version: 1.4 领取 → lease_until - now ≈ 30（不是 300），heartbeat == 0；
2. 不带版本头领取 → lease_until - now ≈ lease（300）；
3. 模拟「领取响应丢失」：领取后不发任何请求，等短租约过期 → 再领取一次，
   日志里应出现「没有收到 worker 的任何请求」；
4. 领取后立刻发一次 /log 或 /heartbeat → 租约续到完整 lease_seconds，heartbeat > 0。
"""
import json, os, sqlite3, subprocess, sys, tempfile, time, urllib.request, urllib.error
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))

SRV_PORT = 8790
BASE = f"http://127.0.0.1:{SRV_PORT}"
ACK = 30.0
LONG_LEASE = 300.0
SHORT_LEASE = 6.0


def req(method, path, data=None, headers=None, timeout=30):
    r = urllib.request.Request(BASE + path, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, resp.read(), resp.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers


def jbody(body):
    return json.loads(body.decode("utf-8"))


def upload(tmp, H, name="a.mp3"):
    audio = tmp / name
    audio.write_bytes(b"ID3" + b"\x00" * 4000)
    boundary = "----b"
    payload = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{name}\"\r\n"
               f"Content-Type: audio/mpeg\r\n\r\n").encode() + audio.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    code, body, _ = req("POST", "/api/jobs", payload,
                        {**H, "Content-Type": f"multipart/form-data; boundary={boundary}"})
    assert code == 200, (code, body)
    return jbody(body)["id"]


def main():
    tmp = Path(tempfile.mkdtemp(prefix="scribe-ack-"))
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
        assert code == 200, (code, body)
        H = {"Cookie": hdrs.get("Set-Cookie").split(";")[0]}

        def set_cfg(lease):
            cfg = {"summary": {"api_key": "", "auto": False},
                   "lease_seconds": lease, "cancel_check_seconds": 5}
            code, body, _ = req("POST", "/api/settings", json.dumps(cfg).encode(),
                                {**H, "Content-Type": "application/json"})
            assert code == 200, (code, body)

        set_cfg(LONG_LEASE)
        con = sqlite3.connect(tmp / "data" / "scribe.db")
        wtok = json.loads(con.execute("SELECT value FROM settings WHERE key='config'").fetchone()[0])["worker_token"]
        W14 = {"X-Worker-Token": wtok, "X-Worker-Id": "w14", "X-Worker-Version": "1.4"}
        WOLD = {"X-Worker-Token": wtok, "X-Worker-Id": "wold"}

        def lease_left(jid):
            row = con.execute("SELECT lease_until, heartbeat FROM jobs WHERE id=?", (jid,)).fetchone()
            return row[0] - time.time(), row[1]

        # ---- 1) 带版本头 1.4 领取 → 短确认租约（≈30s），heartbeat == 0
        jid1 = upload(tmp, H, "a.mp3")
        code, body, _ = req("GET", "/api/worker/next", headers=W14)
        d = jbody(body)
        assert d["job"] and d["job"]["id"] == jid1, d
        left, hb = lease_left(jid1)
        assert abs(left - ACK) < 5.0, f"v1.4 领取的租约不是 {ACK}s：剩余 {left:.1f}s"
        assert hb == 0, f"领取时 heartbeat 应该写 0，实际 {hb}"
        print(f"1) v1.4 领取 → 租约剩余 {left:.1f}s（≈{ACK}），heartbeat={hb} OK")

        # ---- 2) 不带版本头领取 → 完整租约（300s）
        jid2 = upload(tmp, H, "b.mp3")
        code, body, _ = req("GET", "/api/worker/next", headers=WOLD)
        d = jbody(body)
        assert d["job"] and d["job"]["id"] == jid2, d
        left, hb = lease_left(jid2)
        assert abs(left - LONG_LEASE) < 10.0, f"旧版 worker 领取的租约不是 {LONG_LEASE}s：剩余 {left:.1f}s"
        print(f"2) 不带版本头领取 → 租约剩余 {left:.1f}s（≈{LONG_LEASE}）OK")

        # 版本头解析失败也按旧版处理
        jid2b = upload(tmp, H, "b2.mp3")
        code, body, _ = req("GET", "/api/worker/next",
                            headers={**WOLD, "X-Worker-Version": "not-a-version"})
        d = jbody(body)
        assert d["job"] and d["job"]["id"] == jid2b, d
        left, _ = lease_left(jid2b)
        assert abs(left - LONG_LEASE) < 10.0, f"版本头解析失败应给完整租约：剩余 {left:.1f}s"
        print(f"   版本头解析失败 → 租约剩余 {left:.1f}s（≈{LONG_LEASE}）OK")

        # ---- 4) 领取后立刻发一次 /log → 租约续到完整 lease_seconds，heartbeat > 0
        code, body, _ = req("POST", f"/api/worker/{jid1}/log",
                            json.dumps({"entries": [{"ts": time.time(), "msg": "开始下载"}]}).encode(),
                            {**W14, "Content-Type": "application/json"})
        assert code == 200, (code, body)
        d = jbody(body)
        assert d["stale"] is False and d["attempts"] == 1, d
        left, hb = lease_left(jid1)
        assert abs(left - LONG_LEASE) < 10.0, f"/log 没把租约续满：剩余 {left:.1f}s"
        assert hb > 0, f"/log 后 heartbeat 应该 > 0，实际 {hb}"
        print(f"4) 领取后立刻 /log → 租约剩余 {left:.1f}s（≈{LONG_LEASE}），heartbeat={hb:.0f} OK")

        # 同样地，/heartbeat 也能把短租约续满
        jid4 = upload(tmp, H, "d.mp3")
        code, body, _ = req("GET", "/api/worker/next", headers=W14)
        d = jbody(body)
        assert d["job"] and d["job"]["id"] == jid4, d
        left, hb = lease_left(jid4)
        assert abs(left - ACK) < 5.0 and hb == 0, (left, hb)
        code, body, _ = req("POST", f"/api/worker/{jid4}/heartbeat?attempt=1", b"{}",
                            {**W14, "Content-Type": "application/json"})
        assert code == 200, (code, body)
        d = jbody(body)
        assert d["stale"] is False, d
        left, hb = lease_left(jid4)
        assert abs(left - LONG_LEASE) < 10.0, f"心跳没把租约续满：剩余 {left:.1f}s"
        assert hb > 0, f"心跳后 heartbeat 应该 > 0，实际 {hb}"
        print(f"   领取后立刻 /heartbeat → 租约剩余 {left:.1f}s（≈{LONG_LEASE}），heartbeat={hb:.0f} OK")

        # ---- 3) 模拟「领取响应丢失」：领取后不发任何请求，等短租约过期再领取
        set_cfg(SHORT_LEASE)
        jid3 = upload(tmp, H, "c.mp3")
        code, body, _ = req("GET", "/api/worker/next", headers=W14)
        d = jbody(body)
        assert d["job"] and d["job"]["id"] == jid3, d
        left, hb = lease_left(jid3)
        assert abs(left - SHORT_LEASE) < 3.0, f"lease={SHORT_LEASE} 时 min(lease, 30) 应为 {SHORT_LEASE}：剩余 {left:.1f}s"
        assert hb == 0, hb
        print(f"3) 领取后不发任何请求（租约剩余 {left:.1f}s，heartbeat={hb}），等过期…")
        time.sleep(SHORT_LEASE + 1.5)
        code, body, _ = req("GET", "/api/worker/next", headers=W14)
        d = jbody(body)
        assert d["job"] and d["job"]["id"] == jid3, d
        assert d["job"]["attempts"] == 2, d["job"]
        code, body, _ = req("GET", f"/api/jobs/{jid3}/logs", headers=H)
        logs = [l["msg"] for l in jbody(body)["logs"]]
        print("   日志：")
        for m in logs:
            print("     ", m)
        assert any("没有收到 worker 的任何请求" in m for m in logs), logs
        assert any("领取响应可能没送到 worker" in m for m in logs), logs
        print("   重新领取的日志说明「没有收到 worker 的任何请求」OK")

        # 有过活动的任务被回收时，仍用原来的文案
        # 先把上面那个短租约任务删掉，免得它又过期被优先领取
        code, body, _ = req("DELETE", f"/api/jobs/{jid3}", headers=H)
        assert code == 200, (code, body)
        set_cfg(SHORT_LEASE)
        jid5 = upload(tmp, H, "e.mp3")
        code, body, _ = req("GET", "/api/worker/next", headers=W14)
        d = jbody(body)
        assert d["job"] and d["job"]["id"] == jid5, d
        code, body, _ = req("POST", f"/api/worker/{jid5}/heartbeat?attempt=1", b"{}",
                            {**W14, "Content-Type": "application/json"})
        assert code == 200, (code, body)
        time.sleep(SHORT_LEASE + 1.5)
        code, body, _ = req("GET", "/api/worker/next", headers=W14)
        d = jbody(body)
        assert d["job"] and d["job"]["id"] == jid5, d
        assert d["job"]["attempts"] == 2, d["job"]
        code, body, _ = req("GET", f"/api/jobs/{jid5}/logs", headers=H)
        logs = [l["msg"] for l in jbody(body)["logs"]]
        assert any("的租约已过期，任务被重新领取" in m for m in logs), logs
        assert not any("没有收到 worker 的任何请求" in m for m in logs), logs
        print("   有过心跳的任务被回收 → 仍用原本文案 OK")

        print("\n全部通过 ✅")
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=5)
        except Exception:
            srv.kill()


if __name__ == "__main__":
    main()