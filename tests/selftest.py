#!/usr/bin/env python3
"""End-to-end self-test for the serve-stale DNS duty system.

Spawns auth + resolver + web on loopback with the production timing
parameters (fresh TTL 5s, stale window 20s, upstream timeout 2s) and drives
the key interleavings:

  A. basic fetch / fresh-cache hit / TTL countdown / refresh after expiry
  B. upstream timeout after expiry -> stale A (<=20s) -> SERVFAIL beyond
  C. confirmed NXDOMAIN purges the old A; NXDOMAIN is never served stale
  D. a late (delayed) old answer cannot resurrect anything
  E. resolver restart does not extend the old A's validity
  F. web console smoke test (page, mode switch, query, state)
  G. cold start on an empty volume: concurrent init, no "database is locked"
  H. readiness probe is side-effect free; web reports not-ready / recovery
  I. resolver serves standalone while auth is down; web shows SERVFAIL
  J. restart preserves settings/logs/cache; interrupted init is completed

Exits non-zero if any check fails.  Runtime: ~2 minutes.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from dnslib import QTYPE, DNSRecord  # noqa: E402

DOMAIN = "service.example"
AUTH_PORT, RES_PORT, WEB_PORT = 15354, 15353, 18000
TMP = tempfile.mkdtemp(prefix="dns-selftest-")
DB = os.path.join(TMP, "app.db")

env = dict(os.environ)
env.update(
    DB_PATH=DB,
    FIXED_DOMAIN=DOMAIN,
    AUTH_HOST="127.0.0.1",
    AUTH_PORT=str(AUTH_PORT),
    RESOLVER_HOST="127.0.0.1",
    RESOLVER_PORT=str(RES_PORT),
    WEB_PORT=str(WEB_PORT),
    FRESH_TTL="5",
    STALE_WINDOW="20",
    UPSTREAM_TIMEOUT="2",
    DEFAULT_IP="192.0.2.10",
    DEFAULT_DELAY="3",
    PYTHONPATH=ROOT,
    PYTHONUNBUFFERED="1",
)

procs: dict[str, subprocess.Popen] = {}
FAILS: list[str] = []


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def start(name: str, module: str) -> None:
    log = open(os.path.join(TMP, f"{name}.log"), "ab")
    procs[name] = subprocess.Popen(
        [sys.executable, "-m", module],
        cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
    )


def stop(name: str) -> None:
    p = procs.get(name)
    if p and p.poll() is None:
        p.terminate()
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            p.kill()


def set_mode(mode: str, ip: str = "192.0.2.10", delay: float = 3.0) -> None:
    conn = sqlite3.connect(DB, timeout=15)
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute(
        "INSERT INTO control(id, mode, ip, delay_seconds, updated_at)"
        " VALUES (1, ?, ?, ?, ?)"
        " ON CONFLICT(id) DO UPDATE SET mode=excluded.mode, ip=excluded.ip,"
        " delay_seconds=excluded.delay_seconds, updated_at=excluded.updated_at",
        (mode, ip, delay, time.time()),
    )
    conn.commit()
    conn.close()


def get_cache() -> dict | None:
    conn = sqlite3.connect(DB, timeout=15)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM cache WHERE id = 1").fetchone()
    conn.close()
    return dict(row) if row else None


def get_control() -> dict | None:
    conn = sqlite3.connect(DB, timeout=15)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM control WHERE id = 1").fetchone()
    conn.close()
    return dict(row) if row else None


def auth_actions() -> list[tuple]:
    conn = sqlite3.connect(DB, timeout=15)
    rows = conn.execute(
        "SELECT mode, action, detail FROM auth_log ORDER BY id"
    ).fetchall()
    conn.close()
    return rows


def clear_cache() -> None:
    conn = sqlite3.connect(DB, timeout=15)
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("DELETE FROM cache WHERE id = 1")
    conn.commit()
    conn.close()


def dns_query() -> tuple[int, list[tuple], str | None]:
    """Returns (rcode, [(type, data, ttl)], source)."""
    q = DNSRecord.question(DOMAIN, "A")
    data = q.send("127.0.0.1", RES_PORT, timeout=8)
    rep = DNSRecord.parse(data)
    answers = [(QTYPE[rr.rtype], str(rr.rdata), rr.ttl) for rr in rep.rr]
    src = None
    for rr in rep.ar:
        if rr.rtype == QTYPE.TXT:
            txt = str(rr.rdata).strip('"')
            if txt.startswith("source="):
                src = txt.split("=", 1)[1].split()[0]
    return rep.header.rcode, answers, src


def check(name: str, cond: bool, info: str = "") -> None:
    print(f"  [{'PASS' if cond else 'FAIL'}] {name} {info}", flush=True)
    if not cond:
        FAILS.append(name)


def sleep_until(ts: float) -> None:
    time.sleep(max(0.0, ts - time.time()))


def wait_resolver_ready(timeout: float = 25) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            dns_query()
            return True
        except Exception:
            time.sleep(0.3)
    return False


def wait_web_ready(timeout: float = 25) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{WEB_PORT}/api/state", timeout=2
            ) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.3)
    return False


def count_rows(table: str) -> int:
    assert table in ("query_log", "auth_log")
    conn = sqlite3.connect(DB, timeout=15)
    n = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    conn.close()
    return n


def web_state() -> dict:
    with urllib.request.urlopen(
        f"http://127.0.0.1:{WEB_PORT}/api/state", timeout=10
    ) as r:
        return json.load(r)


def web_query() -> dict:
    req = urllib.request.Request(
        f"http://127.0.0.1:{WEB_PORT}/api/query", method="POST"
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def wait_ready_flag(want: bool, timeout: float = 25) -> bool:
    """Wait until /api/state reports resolver_ready == want (probe-based,
    so unlike wait_resolver_ready it has no cache/log side effects)."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if web_state().get("resolver_ready") is want:
                return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


# --------------------------------------------------------------------------
# scenario
# --------------------------------------------------------------------------
def main() -> int:
    print(f"[selftest] workdir={TMP}", flush=True)
    start("auth", "app.auth_server")
    start("resolver", "app.resolver")
    start("web", "app.web")
    try:
        if not (wait_resolver_ready() and wait_web_ready()):
            print("  [FAIL] services did not come up")
            return 1

        # -- G. cold start on an empty volume --------------------------------
        print("G. 空卷冷启动：并发初始化无 database is locked", flush=True)
        alive = all(procs[n].poll() is None for n in ("auth", "resolver", "web"))
        check("G1 三进程并发初始化后全部存活", alive)
        logs = ""
        for n in ("auth", "resolver", "web"):
            with open(os.path.join(TMP, f"{n}.log"), "rb") as f:
                logs += f.read().decode(errors="replace")
        check("G2 启动日志无 database is locked / Traceback",
              "database is locked" not in logs and "Traceback" not in logs)
        ctl = get_control_mode()
        check("G3 默认配置已写入", ctl == "a", f"mode={ctl}")

        # -- A. basic fetch / fresh cache / refresh --------------------------
        print("A. 基本应答与新鲜缓存", flush=True)
        clear_cache()  # the readiness probe already populated the cache
        set_mode("a", "192.0.2.10")
        rc, ans, src = dns_query()
        check("A1 上游取回 A", rc == 0 and ans == [("A", "192.0.2.10", 5)]
              and src == "upstream", f"rcode={rc} ans={ans} src={src}")
        rc, ans, src = dns_query()
        check("A2 命中新鲜缓存", rc == 0 and src == "cache-fresh"
              and ans and ans[0][1] == "192.0.2.10" and 1 <= ans[0][2] <= 5,
              f"ans={ans} src={src}")
        set_mode("a", "192.0.2.20")  # change the A record on the auth side
        rc, ans, src = dns_query()
        check("A3 缓存期内仍给旧 IP", rc == 0 and src == "cache-fresh"
              and ans and ans[0][1] == "192.0.2.10", f"ans={ans} src={src}")
        time.sleep(5.5)
        rc, ans, src = dns_query()
        check("A4 过期后重新取回新 IP", rc == 0 and src == "upstream"
              and ans == [("A", "192.0.2.20", 5)], f"ans={ans} src={src}")
        cache = get_cache()
        fresh_until, stale_until = cache["fresh_until"], cache["stale_until"]

        # -- B. stale on timeout, SERVFAIL beyond the window -----------------
        print("B. 过期+上游超时 -> 旧 A 沿用 <=20s -> SERVFAIL", flush=True)
        set_mode("timeout")
        sleep_until(fresh_until + 0.5)
        t0 = time.time()
        rc, ans, src = dns_query()
        check("B1 上游超时后给旧 A(stale)",
              rc == 0 and src == "cache-stale" and ans
              and ans[0][1] == "192.0.2.20"
              and stale_until - time.time() - 1 <= ans[0][2] <= 20,
              f"ans={ans} src={src} 耗时={time.time()-t0:.1f}s")
        sleep_until(stale_until - 4)
        rc, ans, src = dns_query()
        check("B2 窗口末尾仍是 stale", rc == 0 and src == "cache-stale",
              f"ans={ans} src={src}")
        sleep_until(stale_until + 1)
        rc, ans, src = dns_query()
        check("B3 超过 20s 返回 SERVFAIL", rc == 2 and not ans and src == "none",
              f"rcode={rc} ans={ans} src={src}")

        # -- C. NXDOMAIN purges old A; NXDOMAIN never served stale -----------
        print("C. 确认 NXDOMAIN 清除旧 A；NXDOMAIN 不作过期备用", flush=True)
        set_mode("a", "192.0.2.30")
        rc, ans, src = dns_query()
        assert rc == 0 and src == "upstream", f"setup failed: {rc} {src}"
        set_mode("nxdomain")
        time.sleep(5.5)  # let the fresh A expire
        rc, ans, src = dns_query()
        check("C1 上游确认 NXDOMAIN", rc == 3 and not ans and src == "upstream",
              f"rcode={rc} ans={ans} src={src}")
        cache = get_cache()
        check("C2 旧 A 已被持久清除",
              cache["rcode"] == "NXDOMAIN" and cache["a_record"] is None
              and cache["stale_until"] is None,
              f"cache={cache}")
        set_mode("timeout")
        time.sleep(5.5)  # let the fresh NXDOMAIN expire
        rc, ans, src = dns_query()
        check("C3 NXDOMAIN 不作 stale 备用 -> SERVFAIL",
              rc == 2 and not ans and src == "none",
              f"rcode={rc} ans={ans} src={src}")

        # -- D. late old answer cannot resurrect -----------------------------
        print("D. 超时后迟到的旧答复不能复活记录", flush=True)
        set_mode("a", "192.0.2.40")
        rc, ans, src = dns_query()
        assert rc == 0 and src == "upstream", f"setup failed: {rc} {src}"
        set_mode("delay", "192.0.2.40", 3.0)  # 3s delay > 2s upstream timeout
        time.sleep(5.5)  # fresh A expires
        t0 = time.time()
        rc, ans, src = dns_query()  # upstream times out at 2s; delayed A lands ~1s later
        check("D1 延迟模式下先按超时处理 -> stale",
              rc == 0 and src == "cache-stale" and 1.8 <= time.time() - t0 <= 4,
              f"ans={ans} src={src} 耗时={time.time()-t0:.1f}s")
        time.sleep(1.5)  # the delayed A has now arrived at a closed socket
        set_mode("nxdomain")
        rc, ans, src = dns_query()
        check("D2 随后确认 NXDOMAIN", rc == 3 and src == "upstream",
              f"rcode={rc} src={src}")
        set_mode("timeout")
        time.sleep(5.5)  # past NXDOMAIN freshness; delayed A long arrived
        rc, ans, src = dns_query()
        check("D3 迟到旧 A 未复活任何记录 -> SERVFAIL",
              rc == 2 and not ans, f"rcode={rc} ans={ans} src={src}")
        cache = get_cache()
        check("D4 缓存中仍无 A 记录", cache["a_record"] is None,
              f"cache={cache}")
        delayed = [r for r in auth_actions() if r[0] == "delay" and r[1] == "answered"]
        check("D5 权威端确实发出过延迟应答（被解析器丢弃）", len(delayed) >= 1,
              f"delay 应答次数={len(delayed)}")

        # -- E. restart does not extend validity -----------------------------
        print("E. 重启不延长旧 A 有效期", flush=True)
        set_mode("a", "192.0.2.50")
        rc, ans, src = dns_query()
        assert rc == 0 and src == "upstream", f"setup failed: {rc} {src}"
        stale_until = get_cache()["stale_until"]
        time.sleep(4)
        stop("resolver")
        time.sleep(1)
        start("resolver", "app.resolver")  # restart with the same DB
        set_mode("timeout")
        assert wait_resolver_ready(), "resolver did not come back"
        sleep_until(stale_until - 4)
        rc, ans, src = dns_query()
        check("E1 重启后窗口内仍可用旧 A(绝对期限未变)",
              rc == 0 and src == "cache-stale" and ans
              and ans[0][1] == "192.0.2.50", f"ans={ans} src={src}")
        sleep_until(stale_until + 2)
        rc, ans, src = dns_query()
        check("E2 到达原绝对期限即 SERVFAIL（未被重启延长）",
              rc == 2 and not ans, f"rcode={rc} ans={ans} src={src}")

        # -- F. web console smoke test ---------------------------------------
        print("F. 网页控制台冒烟", flush=True)
        with urllib.request.urlopen(f"http://127.0.0.1:{WEB_PORT}/", timeout=5) as r:
            body = r.read().decode()
        check("F1 主页可访问", r.status == 200 and "DNS" in body)
        req = urllib.request.Request(
            f"http://127.0.0.1:{WEB_PORT}/api/mode",
            data=json.dumps({"mode": "a", "ip": "192.0.2.60"}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            ok = json.load(r)["ok"]
        check("F2 网页切换模式生效", ok and get_control_mode() == "a")
        req = urllib.request.Request(f"http://127.0.0.1:{WEB_PORT}/api/query",
                                     method="POST")
        with urllib.request.urlopen(req, timeout=15) as r:
            res = json.load(r)
        check("F3 网页发起查询并显示来源",
              res["ok"] and res["rcode"] == "NOERROR"
              and res["source"] in ("upstream", "cache-fresh")
              and res["answers"] and res["answers"][0]["data"] == "192.0.2.60",
              f"res={res.get('rcode')} src={res.get('source')}")
        with urllib.request.urlopen(
                f"http://127.0.0.1:{WEB_PORT}/api/state", timeout=5) as r:
            st = json.load(r)
        check("F4 状态接口含控制/缓存/日志",
              st["control"]["mode"] == "a" and st["cache"]
              and len(st["resolver_log"]) > 0 and len(st["auth_log"]) > 0)
        req = urllib.request.Request(
            f"http://127.0.0.1:{WEB_PORT}/api/mode",
            data=json.dumps({"mode": "bogus"}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            urllib.request.urlopen(req, timeout=5)
            check("F5 非法模式被拒绝", False)
        except urllib.error.HTTPError as e:
            check("F5 非法模式被拒绝", e.code == 400)

        # -- H. probe is side-effect free; not-ready / recovery --------------
        print("H. 就绪探针无副作用；网页未就绪提示与恢复", flush=True)
        set_mode("a", "192.0.2.70")
        clear_cache()  # deterministic cache state: the next query must re-fetch
        n0 = count_rows("query_log")
        rc, ans, src = dns_query()
        assert rc == 0 and src == "upstream", f"setup failed: {rc} {src}"
        # the resolver logs a query right after answering it; wait for the
        # row to land so the probe must not change the count afterwards
        for _ in range(50):
            if count_rows("query_log") >= n0 + 1:
                break
            time.sleep(0.1)
        ql_before = count_rows("query_log")
        cache_before = get_cache()
        st = web_state()
        check("H1 运行中的解析器报告就绪", st["resolver_ready"] is True)
        web_state()  # probes the resolver again via the state endpoint
        check("H2 就绪检查不写查询日志",
              count_rows("query_log") == ql_before,
              f"{ql_before} -> {count_rows('query_log')}")
        check("H3 就绪检查不改缓存", get_cache() == cache_before)
        stop("resolver")
        check("H4 解析器停止后变为未就绪", wait_ready_flag(False, 15))
        res = web_query()
        check("H5 网页直接提示未就绪",
              res.get("ok") is False and res.get("not_ready") is True,
              f"res={res}")
        start("resolver", "app.resolver")
        check("H6 解析器恢复后重新就绪", wait_ready_flag(True, 25))
        res = web_query()
        check("H7 恢复后同一接口发起真实 UDP 查询",
              res.get("ok") and res["rcode"] == "NOERROR"
              and res["answers"] and res["answers"][0]["data"] == "192.0.2.70",
              f"res={res.get('rcode')} ans={res.get('answers')}")

        # -- I. resolver standalone while auth is down; web shows SERVFAIL ---
        print("I. 权威端停止：解析器独立按期限应答，网页显示 SERVFAIL", flush=True)
        set_mode("a", "192.0.2.80")
        clear_cache()  # deterministic cache state: the next query must re-fetch
        rc, ans, src = dns_query()
        assert rc == 0 and src == "upstream", f"setup failed: {rc} {src}"
        cache = get_cache()
        fresh_until, stale_until = cache["fresh_until"], cache["stale_until"]
        stop("auth")
        stop("resolver")
        start("resolver", "app.resolver")  # standalone: auth stays down
        check("I1 权威端停止时解析器可独立启动并就绪", wait_ready_flag(True, 25))
        sleep_until(fresh_until + 0.5)
        res = web_query()
        check("I2 过期后按缓存期限给旧 A(stale)",
              res.get("ok") and res["rcode"] == "NOERROR"
              and res["source"] == "cache-stale"
              and res["answers"] and res["answers"][0]["data"] == "192.0.2.80",
              f"res={res.get('rcode')} src={res.get('source')}"
              f" ans={res.get('answers')}")
        sleep_until(stale_until + 1)
        res = web_query()
        check("I3 超过期限网页如实显示 SERVFAIL",
              res.get("ok") and res["rcode"] == "SERVFAIL"
              and res["answers"] == [],
              f"res={res.get('rcode')} ans={res.get('answers')}")

        # -- J. restart preserves state; interrupted init is completed -------
        print("J. 重启保留设置/日志/缓存；中断的初始化可补齐", flush=True)
        set_mode("delay", "192.0.2.99", 4.5)
        cache_before = get_cache()
        ql_before, al_before = count_rows("query_log"), count_rows("auth_log")
        for n in ("auth", "resolver", "web"):
            stop(n)
        start("auth", "app.auth_server")
        start("resolver", "app.resolver")
        start("web", "app.web")
        assert wait_web_ready() and wait_ready_flag(True, 25), \
            "services did not come back"
        ctl = get_control()
        check("J1 重启后设置保留",
              ctl["mode"] == "delay" and ctl["ip"] == "192.0.2.99"
              and ctl["delay_seconds"] == 4.5, f"control={ctl}")
        check("J2 重启后缓存与到期时间照旧", get_cache() == cache_before)
        check("J3 重启后日志保留",
              count_rows("query_log") >= ql_before
              and count_rows("auth_log") >= al_before,
              f"query_log {ql_before}->{count_rows('query_log')}"
              f" auth_log {al_before}->{count_rows('auth_log')}")
        for n in ("auth", "resolver", "web"):
            stop(n)
        conn = sqlite3.connect(DB, timeout=15)  # simulate interrupted init
        conn.execute("DELETE FROM control WHERE id = 1")
        conn.execute("DROP TABLE IF EXISTS auth_log")
        conn.commit()
        conn.close()
        start("web", "app.web")
        assert wait_web_ready(), "web did not come back"
        ctl = get_control()
        check("J4 中断的初始化补齐默认配置",
              ctl is not None and ctl["mode"] == "a"
              and ctl["ip"] == "192.0.2.10" and ctl["delay_seconds"] == 3.0,
              f"control={ctl}")
        conn = sqlite3.connect(DB, timeout=15)
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
        check("J5 中断的初始化补齐缺失的表", "auth_log" in tables,
              f"tables={sorted(tables)}")
    finally:
        for name in list(procs):
            stop(name)
        print(f"[selftest] logs in {TMP}", flush=True)

    print(f"\n{'=' * 60}\n结果: {len(FAILS)} 项失败" if FAILS
          else f"\n{'=' * 60}\n结果: 全部通过", flush=True)
    return 1 if FAILS else 0


def get_control_mode() -> str:
    conn = sqlite3.connect(DB, timeout=15)
    mode = conn.execute("SELECT mode FROM control WHERE id = 1").fetchone()[0]
    conn.close()
    return mode


if __name__ == "__main__":
    sys.exit(main())
