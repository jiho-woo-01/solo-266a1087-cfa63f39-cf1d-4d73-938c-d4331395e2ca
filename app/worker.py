"""
Index / transaction worker.

The Flask web process only writes commands into ``ops_command``; this worker
executes them.  Keeping the long-lived resources here means:

  * restarting the web service does NOT kill a build or the held transaction;
  * all real state still lives in PostgreSQL and the web UI reconciles from it.

Run:  python worker.py
"""

from __future__ import annotations

import json
import os
import random
import select
import socket
import threading
import time
import traceback

import psycopg2
from psycopg2.extras import Json, RealDictCursor

from common import (
    BUILDER_APP,
    CLEANER_APP,
    HOLD_APP,
    INDEX_NAME,
    WORKER_CTRL_APP,
    OrderNoExhausted,
    allocate_order_no,
    allocate_order_no_autocommit,
    connect,
    ensure_schema,
    fetch_activities,
    format_order_no,
    insert_order,
    order_no_value,
    wait_for_database,
)

hold_lock = threading.Lock()
hold_conn = None  # Long-lived connection owning the demo transaction.

# CREATE and DROP INDEX must never run concurrently.
index_op_lock = threading.Lock()

CUSTOMERS = [
    "北京朝阳门店", "上海浦东客户", "深圳南山买家", "杭州西湖电商",
    "广州天河批发", "成都武侯零售", "武汉洪山用户", "南京鼓楼订单",
    "西安雁塔采购", "苏州工业园客户",
]


def log(msg: str) -> None:
    print(f"[worker {time.strftime('%H:%M:%S')}] {msg}", flush=True)


# ---------------------------------------------------------------------------
# Command bookkeeping
# ---------------------------------------------------------------------------

def set_backend_pid(command_id: int, pid: int) -> None:
    conn = connect(autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE ops_command SET backend_pid=%s WHERE id=%s",
                        (pid, command_id))
    finally:
        conn.close()


def finish_command(command_id: int, status: str, result: dict | None = None,
                   error: str | None = None) -> None:
    conn = connect(autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE ops_command
                   SET status=%s, result=%s, error=%s, finished_at=now()
                 WHERE id=%s
                """,
                (status, Json(result) if result is not None else None,
                 error, command_id),
            )
        log(f"command {command_id} -> {status}"
            + (f" ({error.splitlines()[0]})" if error else ""))
    finally:
        conn.close()


def claim_next_command():
    conn = connect(autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                WITH next_cmd AS (
                    SELECT id
                      FROM ops_command
                     WHERE status = 'queued'
                     ORDER BY id
                     FOR UPDATE SKIP LOCKED
                     LIMIT 1
                )
                UPDATE ops_command c
                   SET status = 'running', started_at = now()
                  FROM next_cmd
                 WHERE c.id = next_cmd.id
                RETURNING c.id, c.cmd, c.params
                """
            )
            return cur.fetchone()
    finally:
        conn.close()


def reset_interrupted_commands() -> None:
    """After a worker restart its old backends are gone."""
    conn = connect(autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE ops_command
                   SET status = 'failed',
                       finished_at = now(),
                       error = 'worker 重启，执行中的任务中断（请按数据库实况清理/重试）'
                 WHERE status = 'running'
                """
            )
            cur.execute(
                """
                UPDATE ops_hold
                   SET status = 'lost', finished_at = now()
                 WHERE id = 1 AND status = 'open'
                """
            )
        log("stale running commands / held transactions reset")
    finally:
        conn.close()


def heartbeat_loop() -> None:
    while True:
        try:
            conn = connect(autocommit=True)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO ops_meta(key, value, updated_at)
                    VALUES ('worker_heartbeat', %s, now())
                    ON CONFLICT (key) DO UPDATE
                       SET value = EXCLUDED.value, updated_at = now()
                    """,
                    (Json({"pid": os.getpid(), "host": socket.gethostname()}),),
                )
            conn.close()
        except Exception as exc:  # noqa: BLE001
            log(f"heartbeat failed: {exc}")
        time.sleep(2)


# ---------------------------------------------------------------------------
# Held transaction
# ---------------------------------------------------------------------------

def _hold_alive_locked() -> bool:
    global hold_conn
    if hold_conn is None or hold_conn.closed:
        return False
    try:
        # psycopg2 STATUS_IN_TRANSACTION == 2 etc; anything not READY means
        # a transaction block is open.
        return hold_conn.status == psycopg2.extensions.STATUS_IN_TRANSACTION
    except Exception:  # noqa: BLE001
        return False


def _save_hold_row(pid: int, backend_start: str, order: dict,
                   status: str) -> None:
    conn = connect(autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO ops_hold(id, backend_pid, backend_start, order_id,
                                      order_no, amount, customer_name,
                                      started_at, status, finished_at)
                VALUES (1,%s,%s,%s,%s,%s,%s,now(),%s,
                        CASE WHEN %s = 'open' THEN NULL ELSE now() END)
                ON CONFLICT (id) DO UPDATE SET
                    backend_pid   = EXCLUDED.backend_pid,
                    backend_start = EXCLUDED.backend_start,
                    order_id      = EXCLUDED.order_id,
                    order_no      = EXCLUDED.order_no,
                    amount        = EXCLUDED.amount,
                    customer_name = EXCLUDED.customer_name,
                    started_at    = CASE WHEN EXCLUDED.status='open'
                                         THEN now() ELSE ops_hold.started_at END,
                    status        = EXCLUDED.status,
                    finished_at   = EXCLUDED.finished_at
                """,
                (pid, backend_start, order["id"], order["order_no"],
                 order["amount"], order["customer_name"], status, status),
            )
    finally:
        conn.close()


def handle_hold_begin(command_id: int, params: dict) -> None:
    global hold_conn
    with hold_lock:
        if _hold_alive_locked():
            # Idempotent: a held transaction already exists.
            with hold_conn.cursor() as cur:
                cur.execute(
                    "SELECT order_id, order_no, amount::float8, customer_name "
                    "FROM ops_hold WHERE id=1"
                )
                row = cur.fetchone()
            finish_command(command_id, "done", {
                "reused": True,
                "order": {
                    "id": row[0], "order_no": row[1],
                    "amount": row[2], "customer_name": row[3],
                },
                "pid": hold_conn.get_backend_pid(),
            })
            return

        hold_conn = connect(autocommit=False, app_name=HOLD_APP)
        try:
            customer = (params or {}).get("customer_name") or random.choice(CUSTOMERS)
            amount = float((params or {}).get("amount")
                           or round(random.uniform(19.9, 1999.0), 2))
            # Reserve the number in its own short committed transaction BEFORE
            # opening this long-lived one: the counter row lock is released at
            # once, so quick orders and floor registrations never wait for the
            # held transaction.  On exhaustion nothing is inserted.
            order_no = allocate_order_no_autocommit()
            with hold_conn.cursor() as cur:
                order = insert_order(cur, customer, amount, "held", order_no=order_no)
                pid = hold_conn.get_backend_pid()
                cur.execute(
                    "SELECT backend_start::text FROM pg_stat_activity "
                    "WHERE pid = pg_backend_pid()"
                )
                backend_start = cur.fetchone()[0]
            # Transaction intentionally left UNCOMMITTED.
            _save_hold_row(pid, backend_start, order, "open")
            finish_command(command_id, "done",
                           {"held": True, "pid": pid, "order": order})
            log(f"held transaction pid={pid} order={order['order_no']} "
                "left uncommitted")
        except OrderNoExhausted as exc:
            try:
                hold_conn.rollback()
                hold_conn.close()
            except Exception:  # noqa: BLE001
                pass
            hold_conn = None
            finish_command(command_id, "failed",
                           result={"code": "ORDER_NO_EXHAUSTED"},
                           error=str(exc))
            log(f"hold_begin refused: {exc}")
        except Exception:
            # If insert failed, rollback so the connection stays usable/clean.
            try:
                hold_conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            raise


def handle_hold_commit(command_id: int) -> None:
    global hold_conn
    with hold_lock:
        if not _hold_alive_locked():
            finish_command(command_id, "failed",
                           error="当前没有存活的暂留事务（可能已随重启被数据库回滚）")
            return
        pid = hold_conn.get_backend_pid()
        renumbered = None
        row = None
        try:
            with hold_conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    """
                    SELECT order_id, order_no, amount::float8 AS amount,
                           customer_name
                      FROM ops_hold WHERE id=1 AND status='open'
                    """
                )
                row = cur.fetchone()
                if row and row["order_id"] is not None:
                    original_no = row["order_no"]
                    original_value = order_no_value(original_no)
                    # FOR SHARE pins the floor for the duration of this commit,
                    # so a floor registered concurrently either lands before
                    # this check or waits for this short transaction; the order
                    # can never commit at or below a floor that takes effect
                    # before it.  (An idle hold never holds this lock.)
                    cur.execute(
                        "SELECT floor_no FROM ops_order_number WHERE id=1 "
                        "FOR SHARE"
                    )
                    floor_row = cur.fetchone()
                    floor_value = int(floor_row["floor_no"]) if floor_row else 0
                    # A floor registered after this order was held outranks the
                    # number it had reserved: renumber above the floor and
                    # record the swap in the commit receipt.
                    if original_value is None or original_value <= floor_value:
                        new_no = allocate_order_no(cur)
                        cur.execute(
                            "UPDATE orders SET order_no=%s, status='created' "
                            "WHERE id=%s",
                            (new_no, row["order_id"]),
                        )
                        renumbered = {
                            "old_order_no": original_no,
                            "new_order_no": new_no,
                            "floor_order_no": format_order_no(floor_value),
                            "order_id": row["order_id"],
                        }
                    else:
                        cur.execute(
                            "UPDATE orders SET status='created' WHERE id=%s",
                            (row["order_id"],),
                        )
            hold_conn.commit()
        except OrderNoExhausted as exc:
            # Cannot issue a number above the floor: roll back, so this order
            # does not enter the database at all.
            try:
                hold_conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            _close_hold("rolled_back")
            finish_command(command_id, "failed",
                           result={"code": "ORDER_NO_EXHAUSTED",
                                   "old_order_no": row["order_no"]
                                   if row else None},
                           error=str(exc))
            log(f"hold commit refused: {exc}")
            return
        order_info = _close_hold("committed")
        if renumbered:
            # The receipt's primary order_no is the number actually stored.
            order_info = dict(order_info or {})
            order_info["order_no"] = renumbered["new_order_no"]
        finish_command(command_id, "done", {
            "committed": True, "pid": pid,
            "renumbered": renumbered,
            **(order_info or {}),
        })
        if renumbered:
            log(f"hold committed with renumbered order: "
                f"{renumbered['old_order_no']} -> {renumbered['new_order_no']}")


def handle_hold_rollback(command_id: int) -> None:
    global hold_conn
    with hold_lock:
        if hold_conn is not None and not hold_conn.closed:
            try:
                pid = hold_conn.get_backend_pid()
                hold_conn.rollback()
            except Exception:  # noqa: BLE001
                pid = None
        else:
            pid = None
        order_info = _close_hold("rolled_back")
        finish_command(command_id, "done",
                       {"rolled_back": True, "pid": pid, **(order_info or {})})


def _close_hold(status: str) -> dict | None:
    """Close the hold connection and record final state. Caller holds lock."""
    global hold_conn
    info = None
    conn = connect(autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT order_id, order_no FROM ops_hold WHERE id=1"
            )
            row = cur.fetchone()
            if row:
                info = {"order_id": row[0], "order_no": row[1]}
            cur.execute(
                "UPDATE ops_hold SET status=%s, finished_at=now() WHERE id=1",
                (status,),
            )
    finally:
        conn.close()
    if hold_conn is not None:
        try:
            hold_conn.close()
        except Exception:  # noqa: BLE001
            pass
        hold_conn = None
    return info


# ---------------------------------------------------------------------------
# Index create / cleanup
# ---------------------------------------------------------------------------

def handle_index_create(command_id: int, params: dict) -> None:
    if not index_op_lock.acquire(blocking=False):
        finish_command(command_id, "failed",
                       error="已有索引创建/清理操作在执行，请沿用在途任务或等待结束")
        return
    conn = None
    try:
        conn = connect(autocommit=True, app_name=BUILDER_APP)
        pid = conn.get_backend_pid()
        set_backend_pid(command_id, pid)
        with conn.cursor() as cur:
            existing = _index_flags(cur)
            if existing and existing["valid"] and existing["ready"]:
                finish_command(command_id, "done",
                               {"already_ready": True, "pid": pid})
                return
            if existing:
                finish_command(
                    command_id, "failed",
                    error=("已存在无效索引残留，不能直接创建同名索引；"
                           "请先调用清理（DROP INDEX CONCURRENTLY）"),
                )
                return

            log(f"command {command_id}: CREATE INDEX CONCURRENTLY (pid={pid})")
            # Blocks until the concurrent build finishes; waiting on old
            # transactions is normal and does not block new committed inserts.
            cur.execute(
                f"CREATE INDEX CONCURRENTLY {INDEX_NAME} "
                f"ON orders (created_at)"
            )
            flags = _index_flags(cur)
            if not flags or not flags["valid"]:
                finish_command(command_id, "failed",
                               error="CREATE INDEX 返回但索引仍无效，请清理残留后重试")
            else:
                finish_command(command_id, "done", {
                    "created": True, "pid": pid,
                    "retried": bool((params or {}).get("retry")),
                })
    except Exception as exc:  # noqa: BLE001
        canceled = getattr(exc, "pgcode", None) == "57014" or "cancel" in str(exc).lower()
        # A failed/canceled CIC deterministically leaves an INVALID index.
        finish_command(
            command_id,
            "canceled" if canceled else "failed",
            error=f"{type(exc).__name__}: {exc}".strip(),
        )
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        index_op_lock.release()


def handle_index_cleanup(command_id: int) -> None:
    if not index_op_lock.acquire(blocking=False):
        finish_command(command_id, "failed",
                       error="已有索引创建/清理操作在执行，请等待其结束")
        return
    conn = None
    try:
        conn = connect(autocommit=True, app_name=CLEANER_APP)
        pid = conn.get_backend_pid()
        set_backend_pid(command_id, pid)
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            # Safety rule: a live build must never be cleaned up.
            activities = fetch_activities(cur)
            from common import classify_index_sessions
            build, _, _ = classify_index_sessions(activities)
            if build is not None:
                finish_command(command_id, "failed",
                               error=(f"检测到正在构建的索引会话 "
                                      f"PID {build['pid']}，已拒绝清理；"
                                      "请先取消或等待构建结束"))
                return

        with conn.cursor() as cur:
            flags = _index_flags(cur)
            if flags is None:
                finish_command(command_id, "done",
                               {"already_absent": True, "pid": pid})
                return
            if flags["valid"] and flags["ready"]:
                finish_command(command_id, "failed",
                               error="索引有效且可用，按要求保留，不执行删除")
                return

            log(f"command {command_id}: DROP INDEX CONCURRENTLY (pid={pid})")
            # May wait for old transactions, but takes SHARE UPDATE EXCLUSIVE
            # locks, so new orders can still be inserted and committed.
            cur.execute(f"DROP INDEX CONCURRENTLY {INDEX_NAME}")
            finish_command(command_id, "done",
                           {"cleaned": True, "pid": pid})
    except Exception as exc:  # noqa: BLE001
        finish_command(command_id, "failed",
                       error=f"{type(exc).__name__}: {exc}".strip())
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        index_op_lock.release()


def _index_flags(cur) -> dict | None:
    cur.execute(
        """
        SELECT i.indisvalid AS valid, i.indisready AS ready
          FROM pg_index i
          JOIN pg_class c ON c.oid = i.indexrelid
         WHERE c.relname = %s AND c.relnamespace = 'public'::regnamespace
        """,
        (INDEX_NAME,),
    )
    row = cur.fetchone()
    if not row:
        return None
    if isinstance(row, dict):
        return {"valid": row["valid"], "ready": row["ready"]}
    return {"valid": row[0], "ready": row[1]}


# ---------------------------------------------------------------------------
# Dispatch / main loop
# ---------------------------------------------------------------------------

def dispatch(row) -> None:
    command_id, cmd, params = row
    params = params or {}
    try:
        if cmd == "hold_begin":
            handle_hold_begin(command_id, params)
        elif cmd == "hold_commit":
            handle_hold_commit(command_id)
        elif cmd == "hold_rollback":
            handle_hold_rollback(command_id)
        elif cmd == "index_create":
            handle_index_create(command_id, params)
        elif cmd == "index_cleanup":
            handle_index_cleanup(command_id)
        else:
            finish_command(command_id, "failed", error=f"unknown command: {cmd}")
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        try:
            finish_command(command_id, "failed",
                           error=f"{type(exc).__name__}: {exc}")
        except Exception:  # noqa: BLE001
            pass


def main() -> None:
    log("starting worker, waiting for database ...")
    wait_for_database()
    admin = connect(autocommit=True)
    ensure_schema(admin)
    admin.close()
    reset_interrupted_commands()

    threading.Thread(target=heartbeat_loop, daemon=True).start()

    ctrl = connect(autocommit=True, app_name=WORKER_CTRL_APP)
    with ctrl.cursor() as cur:
        cur.execute("LISTEN ops_cmd")
    log("worker ready; listening for ops_cmd")

    while True:
        try:
            # Drain NOTIFY notifications (low latency wake-up)...
            if select.select([ctrl], [], [], 1.0)[0]:
                ctrl.poll()
                ctrl.notifies.clear()
            # ...and always poll as a robust fallback.
            while True:
                row = claim_next_command()
                if row is None:
                    break
                log(f"claimed command {row[0]} ({row[1]})")
                threading.Thread(target=dispatch, args=(row,),
                                 daemon=True).start()
        except psycopg2.OperationalError as exc:
            log(f"database connection error, reconnecting: {exc}")
            time.sleep(2)
            try:
                ctrl.close()
            except Exception:  # noqa: BLE001
                pass
            wait_for_database()
            ctrl = connect(autocommit=True, app_name=WORKER_CTRL_APP)
            with ctrl.cursor() as cur:
                cur.execute("LISTEN ops_cmd")
        except Exception as exc:  # noqa: BLE001
            log(f"main loop error: {exc}")
            time.sleep(1)


if __name__ == "__main__":
    main()
