#!/usr/bin/env python3
"""租约续期测试（不依赖 worker 进程，直接打服务端接口）：

1. 只推 /log（不调心跳）也能续租，attempts 保持 1；
2. GET 心跳可用（反代只放行 GET 时也能续租）；
3. 租约过期被第二次领取后，第一次的 worker 心跳拿到 stale: true；
4. /next 返回的 job 带 attempts，job 详情带 worker_version。
"""
import json, os, sqlite3, subprocess, sys, tempfile, time, urllib.request, urllib.error
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))

SRV_PORT = 8781
BASE = f"http://127.0.0.1:{SRV_PORT}"
LEASE = 6.0


def req(method, path, data=None, headers=None, timeout=30):
    r = urllib.request.Request(BASE + path, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, resp.read(), resp.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers


def jbody(body):
    return json.loads(body.decode("utf-8"))


def main():
    tmp = Path(tempfile.mkdtemp(prefix="scribe-lease-"))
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
        cfg = {"summary": {"api_key": "", "auto": False},
               "lease_seconds": LEASE, "cancel_check_seconds": 5}
        code, body, _ = req("POST", "/api/settings", json.dumps(cfg).encode(),
                            {**H, "Content-Type": "application/json"})
        assert code == 200, (code, body)
        con = sqlite3.connect(tmp / "data" / "scribe.db")
        wtok = json.loads(con.execute("SELECT value FROM settings WHERE key='config'").fetchone()[0])["worker_token"]
        W = {"X-Worker-Token": wtok, "X-Worker-Id": "w1", "X-Worker-Version": "1.4"}

        # ---- 上传一个任务
        audio = tmp / "a.mp3"
        audio.write_bytes(b"ID3" + b"\x00" * 4000)
        boundary = "----b"
        payload = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.mp3\"\r\n"
                   f"Content-Type: audio/mpeg\r\n\r\n").encode() + audio.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
        code, body, _ = req("POST", "/api/jobs", payload,
                            {**H, "Content-Type": f"multipart/form-data; boundary={boundary}"})
        jid = jbody(body)["id"]
        print("上传 OK", jid)

        # ---- 1) /next 返回 attempts，job 详情带 worker_version
        code, body, _ = req("GET", "/api/worker/next", headers=W)
        d = jbody(body)
        assert d["job"]["id"] == jid, d
        assert d["job"]["attempts"] == 1, d["job"]
        print("1) /next job.attempts =", d["job"]["attempts"], "OK")

        code, body, _ = req("GET", f"/api/jobs/{jid}", headers=H)
        job = jbody(body)
        assert job["worker_version"] == "1.4", job
        assert job["attempts"] == 1, job
        print("   job 详情 worker_version =", job["worker_version"], "OK")

        # ---- 2) 只推 /log 也能续租（不调心跳）
        def lease_left():
            row = con.execute("SELECT lease_until FROM jobs WHERE id=?", (jid,)).fetchone()
            return row[0] - time.time()

        # 先等租约掉到一半以下，再靠 /log 把它顶回去
        time.sleep(LEASE * 0.5)
        before = lease_left()
        code, body, _ = req("POST", f"/api/worker/{jid}/log",
                            json.dumps({"entries": [{"ts": time.time(), "msg": "下载中 50%"}]}).encode(),
                            {**W, "Content-Type": "application/json"})
        assert code == 200, (code, body)
        d = jbody(body)
        assert d["stale"] is False, d
        assert d["attempts"] == 1, d
        after = lease_left()
        assert after > before + 1.0, f"/log 没续租：{before:.1f}s -> {after:.1f}s"
        print(f"2) /log 续租 OK（剩余 {before:.1f}s -> {after:.1f}s，attempts={d['attempts']}）")

        # ---- 3) GET 心跳可用
        time.sleep(LEASE * 0.5)
        before = lease_left()
        code, body, _ = req("GET", f"/api/worker/{jid}/heartbeat?attempt=1", headers=W)
        assert code == 200, (code, body)
        d = jbody(body)
        assert d["ok"] is True and d["stale"] is False, d
        assert d["attempts"] == 1 and d["worker_id"] == "w1", d
        assert d["lease_seconds"] == LEASE, d
        after = lease_left()
        assert after > before + 1.0, f"GET 心跳没续租：{before:.1f}s -> {after:.1f}s"
        print(f"3) GET 心跳 OK（剩余 {before:.1f}s -> {after:.1f}s，lease_seconds={d['lease_seconds']}）")

        # ---- 4) 租约过期 → 被第二个 worker 领取 → 第一个 worker 心跳拿到 stale: true
        print("   等租约过期…")
        time.sleep(LEASE + 1.5)
        W2 = {"X-Worker-Token": wtok, "X-Worker-Id": "w2", "X-Worker-Version": "1.4"}
        code, body, _ = req("GET", "/api/worker/next", headers=W2)
        d = jbody(body)
        assert d["job"] and d["job"]["id"] == jid, d
        assert d["job"]["attempts"] == 2, d["job"]
        print("   第二个 worker 领取成功，attempts =", d["job"]["attempts"])

        # 老持有者（w1，第 1 次）来心跳 → stale
        code, body, _ = req("POST", f"/api/worker/{jid}/heartbeat?attempt=1",
                            b"{}", {**W, "Content-Type": "application/json"})
        assert code == 200, (code, body)
        d = jbody(body)
        assert d["stale"] is True, d
        assert d["attempts"] == 2 and d["worker_id"] == "w2", d
        print("4) 旧 worker 心跳拿到 stale: true OK", d)

        # 老持有者推日志 / 查状态也应该是 stale，且不会把租约顶回去
        code, body, _ = req("POST", f"/api/worker/{jid}/log",
                            json.dumps({"entries": [{"ts": time.time(), "msg": "旧 worker 的日志"}]}).encode(),
                            {**W, "Content-Type": "application/json"})
        d = jbody(body)
        assert d["stale"] is True, d
        code, body, _ = req("GET", f"/api/worker/{jid}/status?attempt=1", headers=W)
        d = jbody(body)
        assert d["stale"] is True, d
        print("   旧 worker 的 /log 与 /status 也返回 stale: true OK")

        # 当前持有者（w2，第 2 次）心跳不 stale
        code, body, _ = req("POST", f"/api/worker/{jid}/heartbeat?attempt=2",
                            b"{}", {**W2, "Content-Type": "application/json"})
        d = jbody(body)
        assert d["stale"] is False and d["attempts"] == 2, d
        print("   当前持有者心跳 stale: false OK")

        # ---- 5) 旧版 worker（不带 attempt / 不带版本头）也能心跳，只是拿不到版本号
        code, body, _ = req("GET", "/api/worker/next", headers={"X-Worker-Token": wtok})
        assert jbody(body)["job"] is None, "任务已被领取，不该再被领"
        code, body, _ = req("POST", f"/api/worker/{jid}/heartbeat", b"{}",
                            {"X-Worker-Token": wtok, "Content-Type": "application/json"})
        assert code == 200, (code, body)
        d = jbody(body)
        assert d["stale"] is False, d
        print("5) 不带 attempt 的旧 worker 心跳仍可用 OK")

        print("\n全部通过 ✅")
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=5)
        except Exception:
            srv.kill()


if __name__ == "__main__":
    main()