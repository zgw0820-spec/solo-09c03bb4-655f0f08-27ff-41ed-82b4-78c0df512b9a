"""端到端自测：启动本地 PostgreSQL 16 与 uvicorn，覆盖缓存命中/回源、
重建期间并发报送确认、空列表缓存、异常崩溃恢复等场景。

用法：
  python3 -I tests/selftest.py
环境变量（可选）：
  PGHOME   解包后的 PostgreSQL 根目录（含 usr/lib/postgresql/16/bin）
  PYLIBS   Python 依赖目录（含 fastapi/psycopg 等）
  PORT     API 端口，默认 8000
"""
from __future__ import annotations

import json
import os
import random
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PGHOME = Path(os.getenv("PGHOME", str(ROOT / ".local" / "pgroot")))
PYLIBS = Path(os.getenv("PYLIBS", str(ROOT / ".local" / "pylibs")))
PGBIN = PGHOME / "usr/lib/postgresql/16/bin"
PGDATA = ROOT / ".local/pgdata-test"
PORT = int(os.getenv("PORT", "8000"))
DSN = "postgresql://alert:alert@localhost:5432/alerts"

sys.path.insert(0, str(PYLIBS))
import psycopg  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name} {detail}")


def wait_port(host: str, port: int, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1):
                return
        except OSError:
            time.sleep(0.3)
    raise RuntimeError(f"port {port} not ready in {timeout}s")


def http(method: str, path: str, body: dict | None = None, expect: int = 200) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"http://127.0.0.1:{PORT}{path}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read())
            if resp.status != expect:
                raise AssertionError(f"{method} {path} status {resp.status} != {expect}")
            return payload
    except urllib.error.HTTPError as exc:
        if exc.code != expect:
            raise
        return json.loads(exc.read())


def run(cmd: list[str], env: dict | None = None, check_rc: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if check_rc and proc.returncode != 0:
        raise RuntimeError(f"cmd failed ({proc.returncode}): {' '.join(cmd)}\n{proc.stderr}")
    return proc


def start_pg() -> subprocess.Popen:
    if PGDATA.exists():
        run(["rm", "-rf", str(PGDATA)])
    env = dict(os.environ)
    env["LD_LIBRARY_PATH"] = ":".join(
        p for p in [
            str(PGHOME / "usr/lib/x86_64-linux-gnu"),
            str(PGHOME / "usr/lib/postgresql/16/lib"),
            env.get("LD_LIBRARY_PATH"),
        ] if p
    )
    run([str(PGBIN / "initdb"), "-D", str(PGDATA), "-U", "postgres", "--auth=trust"], env)
    # 监听本机 5432
    (PGDATA / "postgresql.conf").write_text(
        "listen_addresses = 'localhost'\nport = 5432\nfsync = on\n"
        "synchronous_commit = on\nunix_socket_directories = '/tmp'\n",
        encoding="utf-8",
    )
    logf = open(ROOT / ".local/pg-test.log", "w")
    proc = subprocess.Popen(
        [str(PGBIN / "postgres"), "-D", str(PGDATA)],
        env=env, stdout=logf, stderr=subprocess.STDOUT,
    )
    try:
        wait_port("localhost", 5432)
        run([str(PGBIN / "psql"), "-h", "localhost", "-U", "postgres", "-d", "postgres", "-c",
             "CREATE USER alert WITH PASSWORD 'alert' SUPERUSER;"], env)
        run([str(PGBIN / "psql"), "-h", "localhost", "-U", "postgres", "-d", "postgres", "-c",
             "CREATE DATABASE alerts OWNER alert;"], env)
    except Exception:
        proc.kill()
        proc.wait(timeout=20)
        raise
    return proc


def start_api() -> subprocess.Popen:
    env = dict(os.environ)
    env["PYLIBS"] = str(PYLIBS)
    env["DATABASE_URL"] = DSN
    env["PORT"] = str(PORT)
    logf = open(ROOT / ".local/api-test.log", "w")
    proc = subprocess.Popen(
        [sys.executable, "-I", str(ROOT / "tests" / "_apilaunch.py")],
        cwd=str(ROOT), env=env, stdout=logf, stderr=subprocess.STDOUT,
    )
    try:
        wait_port("127.0.0.1", PORT)
        for _ in range(50):
            try:
                http("GET", "/health")
                return proc
            except Exception:
                time.sleep(0.3)
    except Exception:
        proc.kill()
        proc.wait(timeout=15)
        raise
    proc.kill()
    proc.wait(timeout=15)
    raise RuntimeError("api health check failed")


def wait_pg_ready(timeout: float = 60.0) -> None:
    """TCP 就绪后还需等崩溃恢复（consistent recovery state）完成。"""
    deadline = time.time() + timeout
    last_err = None
    while time.time() < deadline:
        try:
            with psycopg.connect(DSN, connect_timeout=3) as conn:
                conn.execute("SELECT 1")
            return
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            time.sleep(0.5)
    raise RuntimeError(f"postgres not ready in {timeout}s: {last_err}")


def db_count(room: str) -> int:
    with psycopg.connect(DSN) as conn:
        return conn.execute(
            "SELECT count(*) FROM alerts WHERE room_id=%s AND status='pending'", [room]
        ).fetchone()[0]


def db_cache_rows(room: str) -> int:
    with psycopg.connect(DSN) as conn:
        return conn.execute(
            "SELECT count(*) FROM pending_alert_cache WHERE room_id=%s", [room]
        ).fetchone()[0]


def main() -> int:
    print("== 启动本地 PostgreSQL 16 ==")
    pg = start_pg()
    api = None
    try:
        print("== 启动 API ==")
        api = start_api()
        time.sleep(0.5)

        print("[1] 报送与确认基础流程")
        r1 = http("POST", "/alerts", {"room_id": "R-A", "source": "temp-01",
                                      "severity": "critical", "message": "温度过高"}, 201)
        rid = r1["data"]["id"]
        check("报送返回 pending", r1["data"]["status"] == "pending")
        r2 = http("POST", "/alerts", {"room_id": "R-A", "source": "net-02",
                                      "severity": "warning", "message": "链路抖动"}, 201)
        first_query = http("GET", "/rooms/R-A/pending")
        check("首次查询回原表", first_query["source"] == "table", str(first_query))
        time.sleep(1.0)  # 等异步重建
        cached = http("GET", "/rooms/R-A/pending")
        check("二次查询命中缓存", cached["source"] == "cache")
        check("缓存包含 2 条", cached["count"] == 2, str(cached))
        check("缓存与原表一致", db_cache_rows("R-A") == db_count("R-A") == 2)
        ack = http("POST", f"/alerts/{rid}/ack", {"operator": "zhang"}, 200)
        check("确认返回 acked", ack["data"]["status"] == "acked")
        check("重复确认 404", http("POST", f"/alerts/{rid}/ack", {}, 404) is not None)
        check("不存在告警 404", http("POST", "/alerts/999999/ack", {}, 404) is not None)
        time.sleep(0.5)
        after = http("GET", "/rooms/R-A/pending")
        check("确认后缓存同步剔除", after["source"] == "cache" and after["count"] == 1
              and after["alerts"][0]["alert_id"] == r2["data"]["id"], str(after))
        check("确认后缓存与原表一致", db_cache_rows("R-A") == db_count("R-A") == 1)

        print("[2] 空列表也能缓存")
        empty1 = http("GET", "/rooms/R-EMPTY/pending")
        check("空机房首次回原表", empty1["source"] == "table" and empty1["count"] == 0)
        time.sleep(1.0)
        empty2 = http("GET", "/rooms/R-EMPTY/pending")
        check("空机房二次命中缓存且为空", empty2["source"] == "cache" and empty2["count"] == 0)
        # 缓存空列表后新报送仍应出现
        http("POST", "/alerts", {"room_id": "R-EMPTY", "source": "s",
                                 "severity": "info", "message": "m"}, 201)
        time.sleep(0.3)
        empty3 = http("GET", "/rooms/R-EMPTY/pending")
        check("空缓存后新报送立即可见", empty3["count"] == 1, str(empty3))

        print("[3] 显式重建：不丢新报送、不重现已确认")
        rb = http("POST", "/rooms/R-A/rebuild")
        check("同步重建返回 rebuilt=true", rb["rebuilt"] is True)
        again = http("POST", "/rooms/R-A/rebuild")  # 无并发时第二次也会成功重建
        check("重建接口幂等可用", again["rebuilt"] in (True, False))
        rq = http("GET", "/rooms/R-A/pending")
        check("重建后查询仍来自缓存", rq["source"] == "cache")
        check("重建后数据一致", rq["count"] == db_count("R-A") == db_cache_rows("R-A"),
              f"{rq['count']} vs {db_count('R-A')} vs {db_cache_rows('R-A')}")

        print("[4] 重建期间并发报送/确认（压测 2 轮）")
        rooms = [f"CR-{i}" for i in range(4)]
        for round_no in range(2):
            random.seed(1000 + round_no)

            def worker(idx: int) -> None:
                room = random.choice(rooms)
                op = random.random()
                if op < 0.45:
                    http("POST", "/alerts", {"room_id": room, "source": f"w-{idx}",
                                             "severity": "warning", "message": f"m{idx}"}, 201)
                elif op < 0.75:
                    lst = http("GET", f"/rooms/{room}/pending")
                    if lst["alerts"]:
                        aid = random.choice(lst["alerts"])["alert_id"]
                        # 并发下可能已被其他 worker 确认，200/404 都算正常
                        try:
                            http("POST", f"/alerts/{aid}/ack", {})
                        except urllib.error.HTTPError as exc:
                            assert exc.code == 404
                else:
                    http("POST", f"/rooms/{room}/rebuild", {})

            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(worker, range(120)))
            time.sleep(1.5)
            ok = True
            detail = []
            for room in rooms:
                t, c = db_count(room), db_cache_rows(room)
                resp = http("GET", f"/rooms/{room}/pending")
                if not (t == c == resp["count"] and resp["source"] == "cache"):
                    ok = False
                    detail.append(f"{room}: table={t} cache={c} resp={resp['count']}/{resp['source']}")
            check(f"第{round_no + 1}轮后所有机房缓存=原表且命中缓存", ok, "; ".join(detail))

        print("[5] 数据库异常退出（SIGKILL）后恢复")
        # 崩溃前准备一个确认批：R-CRASH 两条同特征告警 -> 查组拿批号
        http("POST", "/alerts", {"room_id": "R-CRASH", "source": "ups",
                                 "severity": "critical", "message": "市电中断"}, 201)
        http("POST", "/alerts", {"room_id": "R-CRASH", "source": "ups",
                                 "severity": "critical", "message": "市电中断"}, 201)
        g5 = http("GET", "/rooms/R-CRASH/groups")
        check("崩溃前查组生成批号", g5["count"] == 1 and g5["groups"][0]["count"] == 2, str(g5))
        crash_batch = g5["groups"][0]["batch_id"]
        api.terminate()
        api.wait(timeout=20)
        pg_pid = pg.pid
        os.kill(pg_pid, signal.SIGKILL)
        pg.wait(timeout=20)
        print(f"  postgres (pid {pg_pid}) 已被 SIGKILL")
        # UNLOGGED 表在崩溃恢复后应被清空（重启后验证）
        pg = start_pg_again()
        wait_pg_ready()
        with psycopg.connect(DSN) as conn:
            cache_n = conn.execute("SELECT count(*) FROM pending_alert_cache").fetchone()[0]
            meta_n = conn.execute("SELECT count(*) FROM cache_meta").fetchone()[0]
            table_n = conn.execute("SELECT count(*) FROM alerts").fetchone()[0]
            pending_n = conn.execute("SELECT count(*) FROM alerts WHERE status='pending'").fetchone()[0]
            batch_n = conn.execute("SELECT count(*) FROM ack_batches").fetchone()[0]
        check("崩溃后 UNLOGGED 缓存被清空", cache_n == 0, f"cache rows={cache_n}")
        check("崩溃后 UNLOGGED 元数据被清空", meta_n == 0, f"meta rows={meta_n}")
        check("已提交告警在普通表中完好", table_n > 0 and pending_n > 0,
              f"table={table_n} pending={pending_n}")
        check("确认批在普通表中完好", batch_n > 0, f"batches={batch_n}")
        api = start_api()
        hit = http("GET", "/rooms/R-A/pending")
        check("恢复后首次查询回原表且拿到已提交待处理告警",
              hit["source"] == "table" and hit["count"] == db_count("R-A") and hit["count"] >= 1,
              str(hit))
        time.sleep(1.0)
        hit2 = http("GET", "/rooms/R-A/pending")
        check("恢复后自动重建、二次查询命中缓存", hit2["source"] == "cache"
              and hit2["count"] == db_count("R-A"), str(hit2))
        # 恢复后写入链路依旧正常
        http("POST", "/alerts", {"room_id": "R-RECOVERED", "source": "s",
                                 "severity": "critical", "message": "after crash"}, 201)
        time.sleep(0.5)
        rec = http("GET", "/rooms/R-RECOVERED/pending")
        check("恢复后报送/查询链路正常", rec["count"] >= 1)

        # 崩溃恢复后：崩溃前拿到的批号仍有效，且只对应查组时看到的告警
        http("POST", "/alerts", {"room_id": "R-CRASH", "source": "ups",
                                 "severity": "critical", "message": "市电中断"}, 201)
        ba5 = http("POST", f"/batches/{crash_batch}/ack", {"operator": "recovery"}, 200)
        check("崩溃后按原批号确认成功", ba5["acked"] == 2 and ba5["snapshot_count"] == 2, str(ba5))
        left5 = http("GET", "/rooms/R-CRASH/pending")
        check("崩溃后新报送的同特征告警仍待处理",
              left5["count"] == 1 and left5["alerts"][0]["source"] == "ups", str(left5))

        print("[6] 查询回包来源标记")
        sample = http("GET", "/rooms/R-A/pending")
        check("回包带 source 字段且取值合法", sample["source"] in ("cache", "table"))
        check("回包带 rebuilding 标记", sample["rebuilding"] in (True, False))

        print("[7] 按机房查告警组与按批确认")
        # 准备：3 条同特征 + 1 条不同特征
        ids_same = []
        for _ in range(3):
            r = http("POST", "/alerts", {"room_id": "R-B", "source": "temp-01",
                                         "severity": "critical", "message": "温度过高"}, 201)
            ids_same.append(r["data"]["id"])
        r_diff = http("POST", "/alerts", {"room_id": "R-B", "source": "net-02",
                                          "severity": "warning", "message": "链路抖动"}, 201)
        http("GET", "/rooms/R-B/pending")  # 触发建缓存
        time.sleep(1.0)
        q2 = http("GET", "/rooms/R-B/pending")
        check("R-B 缓存就绪", q2["source"] == "cache" and q2["count"] == 4, str(q2))

        g = http("GET", "/rooms/R-B/groups")
        check("查组返回 2 个组", g["room_id"] == "R-B" and g["count"] == 2, str(g))
        grp = next((x for x in g["groups"] if x["source"] == "temp-01"), None)
        check("同特征归为一组且条数=3", grp is not None and grp["count"] == 3, str(g))
        check("组带最新报送时间与确认批号",
              bool(grp and grp.get("last_reported_at") and grp.get("batch_id")))
        batch_id = grp["batch_id"]

        # 查组之后：逐条确认 1 条 + 新报送 1 条同特征
        http("POST", f"/alerts/{ids_same[1]}/ack", {"operator": "li"}, 200)
        r_new = http("POST", "/alerts", {"room_id": "R-B", "source": "temp-01",
                                         "severity": "critical", "message": "温度过高"}, 201)

        # 按批确认：确认快照内仍待处理的 2 条，跳过已逐条确认的 1 条
        ba = http("POST", f"/batches/{batch_id}/ack", {"operator": "zhang"}, 200)
        check("按批确认只确认快照内待处理告警", ba["acked"] == 2 and ba["snapshot_count"] == 3, str(ba))
        check("已逐条确认的被跳过", ba["skipped_already_acked"] == 1, str(ba))
        left = http("GET", "/rooms/R-B/pending")
        left_ids = sorted(a["alert_id"] for a in left["alerts"])
        check("查组后新报送与不同特征告警仍待处理",
              left_ids == sorted([r_new["data"]["id"], r_diff["data"]["id"]]), str(left))
        check("按批确认后缓存与原表一致", db_cache_rows("R-B") == db_count("R-B") == 2)

        # 重试同一批号：幂等，不重复确认
        ba2 = http("POST", f"/batches/{batch_id}/ack", {"operator": "zhang"}, 200)
        check("重试按批确认幂等", ba2["acked"] == 0 and ba2["skipped_already_acked"] == 3, str(ba2))
        check("未知批号 404", http("POST", f"/batches/{uuid.uuid4()}/ack", {}, 404) is not None)

        print("[8] 查组快照边界：只含查组时已提交的告警")
        r_a = http("POST", "/alerts", {"room_id": "R-LATE", "source": "s",
                                       "severity": "info", "message": "m"}, 201)
        tx = psycopg.connect(DSN)
        try:
            # 事务内插入但不提交：先从序列拿到告警号
            late_id = tx.execute(
                "INSERT INTO alerts (room_id, source, severity, message)"
                " VALUES ('R-LATE','s','info','m') RETURNING id"
            ).fetchone()[0]
            # 再通过 API 报送一条（拿到更大的告警号并先提交）
            r_b = http("POST", "/alerts", {"room_id": "R-LATE", "source": "s",
                                           "severity": "info", "message": "m"}, 201)
            check("未提交事务更早拿到告警号", late_id < r_b["data"]["id"],
                  f"late={late_id} api={r_b['data']['id']}")
            g8 = http("GET", "/rooms/R-LATE/groups")
            check("未提交告警不进组", g8["count"] == 1 and g8["groups"][0]["count"] == 2, str(g8))
            tx.commit()
            # 提交后按批确认：只应确认查组时看到的 2 条
            ba8 = http("POST", f"/batches/{g8['groups'][0]['batch_id']}/ack", {}, 200)
            check("按批确认不含查组后才提交的告警", ba8["acked"] == 2, str(ba8))
            left8 = http("GET", "/rooms/R-LATE/pending")
            check("更早拿号但后提交的告警仍待处理",
                  left8["count"] == 1 and left8["alerts"][0]["alert_id"] == late_id, str(left8))
        finally:
            tx.close()

        print(f"\n结果：{PASS} 通过，{FAIL} 失败")
        return 1 if FAIL else 0
    finally:
        if api is not None and api.poll() is None:
            api.terminate()
            try:
                api.wait(timeout=15)
            except subprocess.TimeoutExpired:
                api.kill()
        if pg.poll() is None:
            pg.send_signal(signal.SIGTERM)
            try:
                pg.wait(timeout=20)
            except subprocess.TimeoutExpired:
                pg.kill()


def start_pg_again() -> subprocess.Popen:
    env = dict(os.environ)
    env["LD_LIBRARY_PATH"] = ":".join(
        p for p in [
            str(PGHOME / "usr/lib/x86_64-linux-gnu"),
            str(PGHOME / "usr/lib/postgresql/16/lib"),
            env.get("LD_LIBRARY_PATH"),
        ] if p
    )
    logf = open(ROOT / ".local/pg-test.log", "a")
    proc = subprocess.Popen(
        [str(PGBIN / "postgres"), "-D", str(PGDATA)],
        env=env, stdout=logf, stderr=subprocess.STDOUT,
    )
    return proc


if __name__ == "__main__":
    sys.exit(main())
