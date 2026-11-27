"""
Flask operation console for adding an index on orders.created_at online.

The web process is intentionally stateless: every status page / API response is
reconciled from PostgreSQL catalogs and pg_stat_activity.  Long-lived work
(held transaction, CREATE/DROP INDEX CONCURRENTLY) runs in worker.py.
"""

from __future__ import annotations

import random
import time

import psycopg2
from psycopg2.extras import Json

from flask import Flask, jsonify, render_template, request

from common import (
    INDEX_NAME,
    InvalidOrderNo,
    OrderNoExhausted,
    collect_status,
    connect,
    ensure_schema,
    format_order_no,
    insert_order,
    parse_order_no,
    register_floor,
    wait_for_database,
)

app = Flask(__name__)

CUSTOMERS = [
    "北京朝阳门店", "上海浦东客户", "深圳南山买家", "杭州西湖电商",
    "广州天河批发", "成都武侯零售", "武汉洪山用户", "南京鼓楼订单",
]


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

@app.get("/")
def index_page():
    return render_template("index.html", index_name=INDEX_NAME)


@app.get("/api/health")
def health():
    try:
        conn = connect(autocommit=True, connect_timeout=3)
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
        conn.close()
        return jsonify(ok=True)
    except Exception as exc:  # noqa: BLE001
        return jsonify(ok=False, error=str(exc)), 503


@app.get("/api/status")
def api_status():
    try:
        return jsonify(collect_status())
    except Exception as exc:  # noqa: BLE001
        return jsonify(ok=False, error={"code": "DB_ERROR",
                                       "message": str(exc)}), 500


# ---------------------------------------------------------------------------
# Order transactions
# ---------------------------------------------------------------------------

@app.post("/api/hold/begin")
def hold_begin():
    body = request.get_json(silent=True) or {}
    try:
        result = issue_command("hold_begin", {
            "customer_name": body.get("customer_name"),
            "amount": body.get("amount"),
        }, wait=True, timeout=30)
        return jsonify(ok=True, **(result or {}))
    except OrderNoExhausted as exc:
        return jsonify(ok=False, error={
            "code": "ORDER_NO_EXHAUSTED", "message": str(exc)}), 409
    except Exception as exc:  # noqa: BLE001
        return _error("HOLD_BEGIN_FAILED", exc)


@app.post("/api/hold/commit")
def hold_commit():
    try:
        result = issue_command("hold_commit", {}, wait=True, timeout=30)
        return jsonify(ok=True, **(result or {}))
    except OrderNoExhausted as exc:
        return jsonify(ok=False, error={
            "code": "ORDER_NO_EXHAUSTED", "message": str(exc)}), 409
    except Exception as exc:  # noqa: BLE001
        return _error("HOLD_COMMIT_FAILED", exc)


@app.post("/api/hold/rollback")
def hold_rollback():
    try:
        result = issue_command("hold_rollback", {}, wait=True, timeout=30)
        return jsonify(ok=True, **(result or {}))
    except Exception as exc:  # noqa: BLE001
        return _error("HOLD_ROLLBACK_FAILED", exc)


# ---------------------------------------------------------------------------
# Order numbering floor
# ---------------------------------------------------------------------------

@app.post("/api/numbering/floor")
@app.post("/api/order-number/floor")
def numbering_floor():
    """Register the highest SO number seen on a financial receipt.

    The floor is only ever raised: a lower submission is accepted as a no-op
    and the currently effective floor is returned.  Concurrent submissions are
    serialised on the counter row, so the effective floor is their maximum.
    It is stored in PostgreSQL, hence restarts keep displaying/using it.

    Body: ``{"order_no": "SO000000201234"}``.  ``floor`` / ``value`` / ``max_no``
    are accepted as aliases for convenience.
    """
    body = request.get_json(silent=True) or {}
    raw = None
    for key in ("order_no", "floor", "floor_order_no", "value", "max_no"):
        if body.get(key) not in (None, ""):
            raw = body[key]
            break
    try:
        value = parse_order_no(raw)
    except InvalidOrderNo as exc:
        return jsonify(ok=False, error={
            "code": "INVALID_ORDER_NO", "message": str(exc)}), 400
    try:
        result = register_floor(value)
    except Exception as exc:  # noqa: BLE001
        return _error("FLOOR_REGISTER_FAILED", exc)

    result["ok"] = True
    result["message"] = (
        f"发号下限已提升至 {result['floor_order_no']}"
        f"（原下限 {result['previous_floor_order_no']}），此后新号均大于该下限"
        if result["raised"] else
        f"提交号 {format_order_no(value)} 未高于当前下限 "
        f"{result['floor_order_no']}，下限只升不降，保持不变")
    return jsonify(result)


@app.post("/api/orders")
def create_quick_order():
    """Open a *separate* transaction, insert one order and commit at once."""
    body = request.get_json(silent=True) or {}
    customer = body.get("customer_name") or random.choice(CUSTOMERS)
    amount = body.get("amount") or round(random.uniform(19.9, 1999.0), 2)
    started = time.time()
    conn = None
    try:
        # A brand-new connection with autocommit=False: psycopg2 starts a
        # fresh transaction here, fully independent from the held demo tx and
        # from any CIC session.  commit() below makes the order durable.
        # The counter row is only touched by a short UPDATE that is committed
        # with this insert; the held transaction never locks it.
        conn = connect(app_name="web-quick-order")
        cur = conn.cursor()
        order = insert_order(cur, customer, amount, "created")
        # Explicit commit: this must succeed even while CIC waits for old tx.
        conn.commit()
        elapsed_ms = round((time.time() - started) * 1000, 1)
        return jsonify(ok=True, order=order, elapsed_ms=elapsed_ms)
    except OrderNoExhausted as exc:
        # Nothing was inserted: allocation refuses before the INSERT.
        if conn is not None:
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
        return jsonify(ok=False, error={
            "code": "ORDER_NO_EXHAUSTED", "message": str(exc)}), 409
    except Exception as exc:  # noqa: BLE001
        if conn is not None:
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
        return _error("ORDER_INSERT_FAILED", exc)
    finally:
        if conn is not None:
            conn.close()


# ---------------------------------------------------------------------------
# Index operations
# ---------------------------------------------------------------------------

@app.post("/api/index/create")
def index_create():
    return _start_create(retry=False)


@app.post("/api/index/retry")
def index_retry():
    return _start_create(retry=True)


def _start_create(retry: bool):
    try:
        state = collect_status()
    except Exception as exc:  # noqa: BLE001
        return _error("DB_ERROR", exc)

    phase = state["index"]["phase"]

    # Duplicate initiation rides the in-flight build instead of starting a
    # second CREATE INDEX.
    if phase in ("building", "waiting_old_tx"):
        return jsonify(ok=True, reused=True, phase=phase,
                       build=state.get("build"),
                       message="已有在途构建，已沿用同一构建任务，未重复发起")
    if phase == "cleaning":
        return jsonify(ok=False, status=409, error={
            "code": "CLEANUP_IN_PROGRESS",
            "message": "无效索引正在清理中，清理完成后才能发起/重试"}), 409
    if phase == "ready":
        return jsonify(ok=True, already_ready=True, phase="ready",
                       message="索引已存在且有效，无需重复创建")
    if phase == "invalid":
        return jsonify(ok=False, status=409, error={
            "code": "CLEANUP_REQUIRED",
            "message": "存在取消/失败后遗留的无效索引，必须先清理，清理完才能重试"}), 409

    # phase == 'absent': reuse a queued/running command if one already exists.
    existing = _find_active_command("index_create")
    if existing:
        return jsonify(ok=True, reused=True, command_id=existing["id"],
                       message="已有排队/执行中的构建任务，已沿用")

    try:
        cid = issue_command_no_wait("index_create", {"retry": retry})
    except Exception as exc:  # noqa: BLE001
        return _error("COMMAND_FAILED", exc)
    return jsonify(ok=True, queued=True, command_id=cid, phase="absent",
                   message=("已重新加入构建队列" if retry else "已发起 CREATE INDEX CONCURRENTLY"))


@app.post("/api/index/cancel")
def index_cancel():
    try:
        state = collect_status()
    except Exception as exc:  # noqa: BLE001
        return _error("DB_ERROR", exc)

    pids: list[int] = []
    build = state.get("build")
    if build and build.get("pid"):
        pids.append(build["pid"])
    for cmd in state.get("commands", []):
        if (cmd.get("cmd") == "index_create"
                and cmd.get("status") == "running"
                and cmd.get("backend_pid")
                and cmd["backend_pid"] not in pids):
            pids.append(cmd["backend_pid"])

    result = {"signalled_pids": [], "canceled_queued": 0}
    conn = None
    try:
        conn = connect(autocommit=True)
        cur = conn.cursor()
        for pid in pids:
            cur.execute("SELECT pg_cancel_backend(%s)", (pid,))
            ok = cur.fetchone()[0]
            result["signalled_pids"].append({"pid": pid, "accepted": ok})
        # A queued (not yet claimed) build can be canceled directly.
        cur.execute(
            """
            UPDATE ops_command
               SET status='canceled', finished_at=now(),
                   error='用户在发起后、执行前取消'
             WHERE cmd='index_create' AND status='queued'
            """
        )
        result["canceled_queued"] = cur.rowcount
    except Exception as exc:  # noqa: BLE001
        return _error("CANCEL_FAILED", exc)
    finally:
        if conn is not None:
            conn.close()

    result["ok"] = True
    result["message"] = "已发送取消信号；CONCURRENTLY 构建中断后会留下无效索引，需清理"
    return jsonify(result)


@app.post("/api/index/cleanup")
def index_cleanup():
    try:
        state = collect_status()
    except Exception as exc:  # noqa: BLE001
        return _error("DB_ERROR", exc)

    phase = state["index"]["phase"]

    # Safety rule, enforced server-side: a live build is never residue.
    if phase in ("building", "waiting_old_tx"):
        return jsonify(ok=False, status=409, error={
            "code": "BUILD_IN_PROGRESS",
            "message": "检测到索引正在构建（pg_stat_activity 有活动会话），不能当作残留清理"}), 409
    if phase == "ready":
        return jsonify(ok=False, status=409, error={
            "code": "INDEX_VALID",
            "message": "索引已经可用，按要求保留，不清理有效索引"}), 409
    if phase == "absent":
        return jsonify(ok=True, already_absent=True,
                       message="没有需要清理的索引")
    if phase == "cleaning":
        existing = _find_active_command("index_cleanup")
        return jsonify(ok=True, reused=True, phase="cleaning",
                       command_id=existing["id"] if existing else None,
                       message="清理已在进行中（可能在等待旧事务结束）")

    # phase == 'invalid'
    existing = _find_active_command("index_cleanup")
    if existing:
        return jsonify(ok=True, reused=True, command_id=existing["id"],
                       message="清理任务已在执行")
    try:
        cid = issue_command_no_wait("index_cleanup", {})
    except Exception as exc:  # noqa: BLE001
        return _error("COMMAND_FAILED", exc)
    return jsonify(ok=True, queued=True, command_id=cid,
                   message="已发起 DROP INDEX CONCURRENTLY 清理残留")


# ---------------------------------------------------------------------------
# Command helpers
# ---------------------------------------------------------------------------

def issue_command_no_wait(cmd: str, params: dict) -> int:
    conn = connect()
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO ops_command(cmd, params) VALUES (%s, %s) RETURNING id",
            (cmd, Json(params or {})),
        )
        cid = cur.fetchone()[0]
        cur.execute("SELECT pg_notify('ops_cmd', %s)", (str(cid),))
        conn.commit()
        return cid
    finally:
        conn.close()


def issue_command(cmd: str, params: dict, wait: bool = True,
                  timeout: float = 30.0) -> dict | None:
    cid = issue_command_no_wait(cmd, params)
    if not wait:
        return {"id": cid}

    deadline = time.time() + timeout
    conn = connect()
    try:
        cur = conn.cursor()
        while time.time() < deadline:
            cur.execute(
                "SELECT status, result, error FROM ops_command WHERE id=%s",
                (cid,),
            )
            status, result, error = cur.fetchone()
            if status in ("done", "failed", "canceled"):
                if status != "done":
                    if result and result.get("code") == "ORDER_NO_EXHAUSTED":
                        raise OrderNoExhausted(error or "订单号已用尽")
                    raise RuntimeError(error or f"command {cid} {status}")
                return {"id": cid, **(result or {})}
            time.sleep(0.15)
        raise TimeoutError(f"worker 在 {timeout}s 内未完成命令 {cmd}#{cid}")
    finally:
        conn.close()


def _find_active_command(cmd: str) -> dict | None:
    conn = connect()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, status, backend_pid
              FROM ops_command
             WHERE cmd = %s AND status IN ('queued', 'running')
             ORDER BY id DESC LIMIT 1
            """,
            (cmd,),
        )
        row = cur.fetchone()
        if not row:
            return None
        return {"id": row[0], "status": row[1], "backend_pid": row[2]}
    finally:
        conn.close()


def _error(code: str, exc: Exception):
    app.logger.exception(code)
    return jsonify(ok=False, error={"code": code, "message": str(exc)}), 500


def init() -> None:
    wait_for_database()
    conn = connect(autocommit=True)
    try:
        ensure_schema(conn)
    finally:
        conn.close()


# gunicorn imports `web:app`; initialize schema at import/boot.
init()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(__import__("os").environ.get("PORT", "8000")),
            threaded=True, debug=False)
