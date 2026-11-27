"""
Shared database helpers and *database-truth* status reconciliation.

The single source of truth for the index state is PostgreSQL itself:
  * pg_index / pg_class      -> does the index exist? is it valid/ready?
  * pg_stat_activity         -> is a CREATE/DROP INDEX CONCURRENTLY running?
  * ops_hold / ops_command   -> bookkeeping for the demo transaction and jobs

The Flask web process is stateless.  Restarting it must not change what the
page shows: :func:`collect_status` rebuilds everything from the database.
"""

from __future__ import annotations

import os
import re
import time
from datetime import datetime, timezone

import psycopg2
from psycopg2.extras import RealDictCursor

INDEX_NAME = os.environ.get("INDEX_NAME", "idx_orders_created_at")
TABLE_NAME = os.environ.get("TABLE_NAME", "orders")
HOLD_APP = "order-hold-tx"
BUILDER_APP = "order-index-builder"
CLEANER_APP = "order-index-cleaner"
WORKER_CTRL_APP = "order-worker-ctrl"

# ---------------------------------------------------------------------------
# Order numbering
#
# New orders keep the historical "SO" + 12 digits format.  The last allocated
# number and the operator-set floor live in the single-row table
# ``ops_order_number`` so that:
#   * the floor survives web/worker restarts (it is database state);
#   * concurrent registrations atomically collapse to the maximum floor;
#   * allocation is a short row UPDATE, so it never waits for the long-lived
#     held transaction (that transaction never touches this row).
# ---------------------------------------------------------------------------
ORDER_NO_PREFIX = "SO"
ORDER_NO_DIGITS = 12
ORDER_NO_MAX = 10 ** ORDER_NO_DIGITS - 1
SCHEMA_LOCK_KEY = 728190341

_ORDER_NO_INPUT_RE = re.compile(r"^(?:SO)?(\d{1,12})$", re.IGNORECASE)
_ORDER_NO_RE = re.compile(r"^SO(\d{12})$", re.IGNORECASE)


class OrderNoError(RuntimeError):
    """Base class for order-number problems."""


class InvalidOrderNo(OrderNoError):
    """The operator supplied something that is not a usable SO order number."""


class OrderNoExhausted(OrderNoError):
    """SO + 12 digits has no number left."""


def format_order_no(value: int) -> str:
    if not isinstance(value, int) or isinstance(value, bool) \
            or value < 0 or value > ORDER_NO_MAX:
        raise InvalidOrderNo(
            f"订单号超出范围：应为 0 到 {ORDER_NO_MAX}（SO 加 12 位数字）")
    return f"{ORDER_NO_PREFIX}{value:0{ORDER_NO_DIGITS}d}"


def parse_order_no(raw) -> int:
    """Normalise an operator-supplied floor to its numeric part.

    Accepts ``SO000000201234``, ``000000201234``, ``201234`` or an integer.
    The *issued* numbers always keep the canonical SO + 12 digits format.
    """
    if raw is None:
        raise InvalidOrderNo("请填写回单上最大的 SO 订单号")
    if isinstance(raw, bool):
        raise InvalidOrderNo("订单号格式应为 SO 加 12 位数字，例如 SO000000201234")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, float):
        if not raw.is_integer():
            raise InvalidOrderNo("订单号必须是整数（SO 加 12 位数字）")
        value = int(raw)
    else:
        text = str(raw).strip().upper()
        if not text:
            raise InvalidOrderNo("请填写回单上最大的 SO 订单号")
        match = _ORDER_NO_INPUT_RE.match(text)
        if not match:
            raise InvalidOrderNo(
                "订单号格式应为 SO 加 12 位数字，例如 SO000000201234")
        value = int(match.group(1))
    if value < 0 or value > ORDER_NO_MAX:
        raise InvalidOrderNo(
            f"订单号超出范围：最多 {ORDER_NO_MAX}（SO 加 12 位数字）")
    return value


def order_no_value(order_no) -> int | None:
    """Numeric part of an existing order number, or None if it is not SO+12."""
    if order_no is None:
        return None
    match = _ORDER_NO_RE.match(str(order_no).strip())
    return int(match.group(1)) if match else None


def read_number_state(cur) -> dict:
    """Current floor / last allocated number, straight from the database."""
    cur.execute(
        """
        SELECT floor_no,
               last_no,
               floor_updated_at::text AS floor_updated_at,
               to_char(floor_updated_at, 'YYYY-MM-DD HH24:MI:SS')
                   AS floor_updated_text
          FROM ops_order_number
         WHERE id = 1
        """
    )
    row = cur.fetchone()
    if row is None:
        floor_no, last_no, updated_at, updated_text = 0, 0, None, None
    elif isinstance(row, dict):
        floor_no, last_no = int(row["floor_no"]), int(row["last_no"])
        updated_at = row["floor_updated_at"]
        updated_text = row["floor_updated_text"]
    else:
        floor_no, last_no = int(row[0]), int(row[1])
        updated_at, updated_text = row[2], row[3]

    highest = max(floor_no, last_no)
    exhausted = highest >= ORDER_NO_MAX
    next_value = None if exhausted else highest + 1
    return {
        "floor_value": floor_no,
        "floor_order_no": format_order_no(floor_no),
        "last_value": last_no,
        "last_order_no": format_order_no(last_no),
        "next_value": next_value,
        "next_order_no": format_order_no(next_value) if next_value is not None else None,
        "exhausted": exhausted,
        "max_order_no": format_order_no(ORDER_NO_MAX),
        "prefix": ORDER_NO_PREFIX,
        "digits": ORDER_NO_DIGITS,
        "floor_updated_at": updated_at,
        "floor_updated_text": updated_text,
    }


def allocate_order_no(cur) -> str:
    """Reserve the next number > effective floor using an existing cursor.

    The caller owns the transaction.  ``last_no`` and ``floor_no`` are advanced
    with ``GREATEST`` under the row lock, so concurrent allocations/registrations
    are serialised and can never hand out a number <= the floor.

    Raises :class:`OrderNoExhausted` *before* consuming anything when the
    SO + 12 digit space is used up; the caller must then abort the insert.
    """
    cur.execute(
        """
        UPDATE ops_order_number
           SET last_no = GREATEST(last_no, floor_no) + 1,
               updated_at = now()
         WHERE id = 1
           AND GREATEST(last_no, floor_no) < %s
        RETURNING last_no
        """,
        (ORDER_NO_MAX,),
    )
    row = cur.fetchone()
    if row is None:
        raise OrderNoExhausted(
            f"发号失败：SO 订单号已用尽（最大号 {format_order_no(ORDER_NO_MAX)}），"
            "本次订单未入库")
    value = int(row["last_no"] if isinstance(row, dict) else row[0])
    return format_order_no(value)


def allocate_order_no_autocommit() -> str:
    """Reserve a number in its own short committed transaction.

    Used by the held transaction *before* it goes idle: the counter row lock
    must be released immediately so quick orders never wait for the hold.
    """
    conn = connect(autocommit=True)
    try:
        with conn.cursor() as cur:
            return allocate_order_no(cur)
    finally:
        conn.close()


def insert_order(cur, customer_name, amount, status: str = "created",
                 order_no: str | None = None) -> dict:
    """INSERT one order, allocating a number above the floor when not given.

    Raising :class:`OrderNoExhausted` happens before the INSERT, so the caller
    simply aborts the transaction: nothing is written to ``orders``.
    """
    if order_no is None:
        order_no = allocate_order_no(cur)
    cur.execute(
        """
        INSERT INTO orders(order_no, customer_name, amount, status)
        VALUES (%s, %s, %s, %s)
        RETURNING id, order_no, amount::float8 AS amount, customer_name,
                  status, created_at::text AS created_at
        """,
        (order_no, customer_name, amount, status),
    )
    row = cur.fetchone()
    if isinstance(row, dict):
        return dict(row)
    return {
        "id": row[0], "order_no": row[1], "amount": row[2],
        "customer_name": row[3], "status": row[4], "created_at": row[5],
    }


def register_floor(value: int) -> dict:
    """Atomically raise the floor; a lower value is a no-op (never lowers).

    Concurrent registrations serialise on the single row and the effective
    floor is the maximum submitted value.
    """
    conn = connect()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT floor_no FROM ops_order_number WHERE id = 1 FOR UPDATE"
            )
            row = cur.fetchone()
            if row is None:
                raise RuntimeError("ops_order_number 尚未初始化，无法登记发号下限")
            previous = int(row["floor_no"])
            effective = max(previous, value)
            if effective > previous:
                cur.execute(
                    """
                    UPDATE ops_order_number
                       SET floor_no = %s,
                           last_no = GREATEST(last_no, %s),
                           floor_updated_at = now(),
                           updated_at = now()
                     WHERE id = 1
                    """,
                    (effective, effective),
                )
            state = read_number_state(cur)
        conn.commit()
        return {
            "previous_floor_value": previous,
            "previous_floor_order_no": format_order_no(previous),
            "raised": effective > previous,
            **state,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

DEFAULT_DSN = "postgresql://orders:orders@127.0.0.1:5432/ordersdb"

# Matches both "CREATE INDEX CONCURRENTLY ..." and plain "CREATE INDEX ...".
CREATE_INDEX_RE = re.compile(r"create\s+(unique\s+)?index\b", re.IGNORECASE)
DROP_INDEX_RE = re.compile(r"drop\s+index\b", re.IGNORECASE)


def dsn() -> str:
    return os.environ.get("DATABASE_URL", DEFAULT_DSN)


def connect(autocommit: bool = False, app_name: str | None = None,
            connect_timeout: int = 5):
    kwargs = {"connect_timeout": connect_timeout}
    if app_name:
        kwargs["application_name"] = app_name
    conn = psycopg2.connect(dsn(), **kwargs)
    conn.autocommit = autocommit
    return conn


def wait_for_database(timeout: float = 90.0) -> None:
    """Block until PostgreSQL accepts connections (used at process start)."""
    deadline = time.time() + timeout
    last_err: Exception | None = None
    while time.time() < deadline:
        try:
            conn = connect(autocommit=True, connect_timeout=3)
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
            conn.close()
            return
        except Exception as exc:  # noqa: BLE001 - startup retry
            last_err = exc
            time.sleep(1.0)
    raise RuntimeError(f"database not reachable after {timeout}s: {last_err}")


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ops_command (
    id           BIGSERIAL PRIMARY KEY,
    cmd          TEXT NOT NULL,
    params       JSONB NOT NULL DEFAULT '{}'::jsonb,
    status       TEXT NOT NULL DEFAULT 'queued',
    result       JSONB,
    error        TEXT,
    backend_pid  INTEGER,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at   TIMESTAMPTZ,
    finished_at  TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_ops_command_queued
    ON ops_command (id) WHERE status = 'queued';

CREATE TABLE IF NOT EXISTS ops_hold (
    id            INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    backend_pid   INTEGER,
    backend_start TIMESTAMPTZ,
    order_id      BIGINT,
    order_no      TEXT,
    amount        NUMERIC(12,2),
    customer_name TEXT,
    started_at    TIMESTAMPTZ,
    status        TEXT NOT NULL DEFAULT 'none',
    finished_at   TIMESTAMPTZ
);
INSERT INTO ops_hold (id, status) VALUES (1, 'none')
ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS ops_meta (
    key        TEXT PRIMARY KEY,
    value      JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Order-number allocation state (single row).  `floor_no` is the operator-set
-- lower bound: every newly issued number is strictly greater than it.  It only
-- ever grows.  `last_no` is the last number handed out.  Both live in the
-- database so a web/worker restart keeps the effective floor.
CREATE TABLE IF NOT EXISTS ops_order_number (
    id               SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    floor_no         BIGINT NOT NULL DEFAULT 0
                     CHECK (floor_no BETWEEN 0 AND 999999999999),
    last_no          BIGINT NOT NULL DEFAULT 0
                     CHECK (last_no BETWEEN 0 AND 999999999999),
    floor_updated_at TIMESTAMPTZ,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Guarantee the single counter row exists.  On first initialisation
-- `last_no` starts from the highest SO number already in `orders` so a docker
-- setup with sample data never re-issues a number.  Guarded on `orders`
-- existing so a bare database can still be initialised.
DO $$
DECLARE seed BIGINT := 0;
BEGIN
    IF to_regclass('public.orders') IS NOT NULL THEN
        SELECT COALESCE(max(substring(order_no FROM 3)::BIGINT), 0)
          INTO seed
          FROM orders
         WHERE order_no ~ '^SO[0-9]{12}$';
    END IF;
    INSERT INTO ops_order_number (id, floor_no, last_no)
    VALUES (1, 0, seed)
    ON CONFLICT (id) DO NOTHING;
END $$;
"""


def ensure_schema(conn) -> None:
    # web (multiple gunicorn workers) and worker may run this concurrently.
    # A session advisory lock serialises CREATE TABLE IF NOT EXISTS so the
    # race cannot surface as "duplicate key / relation already exists".
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_lock(%s)", (SCHEMA_LOCK_KEY,))
        try:
            cur.execute(SCHEMA_SQL)
        finally:
            cur.execute("SELECT pg_advisory_unlock(%s)", (SCHEMA_LOCK_KEY,))
    conn.commit()


# ---------------------------------------------------------------------------
# Low level truth queries
# ---------------------------------------------------------------------------

def fetch_index_info(cur) -> dict | None:
    cur.execute(
        """
        SELECT c.oid            AS index_oid,
               c.relname        AS index_name,
               n.nspname        AS schema_name,
               i.indisvalid     AS valid,
               i.indisready     AS ready,
               i.indisunique    AS unique,
               i.indislive      AS live,
               pg_get_indexdef(i.indexrelid) AS definition,
               pg_relation_size(i.indexrelid) AS size_bytes,
               pg_size_pretty(pg_relation_size(i.indexrelid)) AS size_pretty
        FROM pg_index i
        JOIN pg_class c     ON c.oid = i.indexrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relname = %s
          AND n.nspname = 'public'
        """,
        (INDEX_NAME,),
    )
    return cur.fetchone()


def fetch_activities(cur) -> list[dict]:
    cur.execute(
        """
        SELECT pid,
               usename,
               application_name,
               state,
               left(query, 500) AS query,
               wait_event_type,
               wait_event,
               extract(EPOCH FROM now() - query_start) AS query_age_s,
               extract(EPOCH FROM now() - xact_start)  AS xact_age_s,
               query_start::text AS query_start,
               xact_start::text  AS xact_start,
               backend_start::text AS backend_start
        FROM pg_stat_activity
        WHERE datname = current_database()
          AND pid <> pg_backend_pid()
        """
    )
    return list(cur.fetchall())


def classify_index_sessions(activities: list[dict]) -> tuple[dict | None, dict | None, list[dict]]:
    """Return (build_session, drop_session, all_blocker_candidates)."""
    builds: list[dict] = []
    drops: list[dict] = []
    for act in activities:
        query = act.get("query") or ""
        if act.get("state") != "active" or INDEX_NAME not in query:
            continue
        if CREATE_INDEX_RE.search(query):
            builds.append(act)
        elif DROP_INDEX_RE.search(query):
            drops.append(act)

    build = _pick_primary(builds, BUILDER_APP)
    drop = _pick_primary(drops, CLEANER_APP)
    return build, drop, builds


def _pick_primary(sessions: list[dict], preferred_app: str) -> dict | None:
    if not sessions:
        return None
    for s in sessions:
        if s.get("application_name") == preferred_app:
            return s
    # Oldest running statement is the coordinating backend.
    return sorted(sessions, key=lambda s: s.get("query_age_s") or 0, reverse=True)[0]


def find_active_build_pid(conn) -> int | None:
    """Safety helper used by cleanup: is a CREATE INDEX session live?"""
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        activities = fetch_activities(cur)
    build, _, _ = classify_index_sessions(activities)
    return int(build["pid"]) if build else None


# ---------------------------------------------------------------------------
# Reconciliation + full status snapshot
# ---------------------------------------------------------------------------

def reconcile(cur) -> None:
    """Mark bookkeeping rows whose PostgreSQL backend is already gone."""
    # Stale running commands (worker died / web restart does not kill worker,
    # but worker restart or container recycle does kill its backends).
    cur.execute(
        """
        UPDATE ops_command c
           SET status = 'failed',
               finished_at = now(),
               error = COALESCE(c.error,
                                '执行进程/数据库连接已消失（可能发生过重启）')
         WHERE c.status = 'running'
           AND c.backend_pid IS NOT NULL
           AND c.started_at < now() - interval '3 seconds'
           AND NOT EXISTS (
                   SELECT 1 FROM pg_stat_activity a
                    WHERE a.pid = c.backend_pid)
        """
    )
    # Stale held transaction.  Match backend_start too so a reused PID is
    # not mistaken for the original session.
    cur.execute(
        """
        UPDATE ops_hold h
           SET status = 'lost',
               finished_at = now()
         WHERE h.id = 1
           AND h.status = 'open'
           AND NOT EXISTS (
                   SELECT 1 FROM pg_stat_activity a
                    WHERE a.pid = h.backend_pid
                      AND a.backend_start IS NOT DISTINCT FROM h.backend_start)
        """
    )
    # Stale worker heartbeat is interpreted at read time.


def collect_status(conn=None) -> dict:
    own_conn = conn is None
    if own_conn:
        conn = connect()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            reconcile(cur)
            conn.commit()

            index = fetch_index_info(cur)
            activities = fetch_activities(cur)
            build, drop, _ = classify_index_sessions(activities)

            cur.execute(
                """
                SELECT backend_pid, backend_start::text AS backend_start,
                       order_id, order_no, amount::float8 AS amount,
                       customer_name, started_at::text AS started_at,
                       status, finished_at::text AS finished_at
                  FROM ops_hold WHERE id = 1
                """
            )
            hold_row = cur.fetchone()

            cur.execute(
                """
                SELECT id, cmd, status, error, backend_pid,
                       params, result,
                       extract(EPOCH FROM now() - created_at) AS age_s,
                       to_char(created_at, 'YYYY-MM-DD HH24:MI:SS') AS created_text
                  FROM ops_command
                 ORDER BY id DESC LIMIT 14
                """
            )
            commands = [dict(r) for r in cur.fetchall()]

            cur.execute(
                """
                SELECT value,
                       extract(EPOCH FROM now() - updated_at) AS age_s
                  FROM ops_meta WHERE key = 'worker_heartbeat'
                """
            )
            hb = cur.fetchone()

            cur.execute("SELECT count(*)::bigint AS n FROM orders")
            order_count = cur.fetchone()["n"]

            number_state = read_number_state(cur)

            cur.execute(
                """
                SELECT id, order_no, customer_name,
                       amount::float8 AS amount, status,
                       created_at::text AS created_at
                  FROM orders ORDER BY id DESC LIMIT 9
                """
            )
            recent = [dict(r) for r in cur.fetchall()]

            cur.execute("SELECT version() AS v")
            version = cur.fetchone()["v"]

        hold = _build_hold_view(hold_row, activities)
        blockers = _build_blockers(activities, build, hold)
        index_view = _build_index_view(index, build, drop, blockers)
        build_view = _session_view(build) if build else None
        drop_view = _session_view(drop) if drop else None

        if build_view:
            # Attach the owning command id if we know it.
            for c in commands:
                if c.get("status") == "running" and c.get("cmd") == "index_create" \
                        and c.get("backend_pid") == build_view["pid"]:
                    build_view["command_id"] = c["id"]
                    break

        worker = {
            "alive": bool(hb and (hb["age_s"] is None or hb["age_s"] < 6)),
            "heartbeat_age_s": float(hb["age_s"]) if hb and hb["age_s"] is not None else None,
            "info": (hb["value"] if hb else None),
        }

        return {
            "ok": True,
            "db": {"ok": True, "version": version},
            "index": index_view,
            "build": build_view,
            "cleanup_session": drop_view,
            "hold": hold,
            "numbering": number_state,
            "blockers": blockers,
            "commands": commands,
            "worker": worker,
            "order_count": order_count,
            "recent_orders": recent,
            "server_time": datetime.now(timezone.utc).isoformat(),
        }
    finally:
        if own_conn:
            conn.close()


def _build_hold_view(row: dict | None, activities: list[dict]) -> dict | None:
    if not row:
        return None
    view = dict(row)
    view["active"] = False
    if row.get("status") == "open" and row.get("backend_pid") is not None:
        act = next((a for a in activities if a["pid"] == row["backend_pid"]), None)
        if act is not None:
            view["active"] = True
            view["state"] = act.get("state")
            view["xact_age_s"] = _round(act.get("xact_age_s"))
            view["wait_event"] = act.get("wait_event")
            view["wait_event_type"] = act.get("wait_event_type")
        else:
            view["status"] = "lost"
    return view


def _build_blockers(activities: list[dict], build: dict | None,
                    hold: dict | None) -> list[dict]:
    """Old transactions that the concurrent build / drop is waiting on."""
    blockers: list[dict] = []
    build_age = build.get("query_age_s") if build else None
    hold_pid = hold.get("backend_pid") if hold else None
    for act in activities:
        if act.get("xact_age_s") is None:
            continue
        if build and act["pid"] == build["pid"]:
            continue
        age = float(act["xact_age_s"])
        # A transaction older than the DDL statement predates its snapshot and
        # is one of the transactions CREATE/DROP INDEX CONCURRENTLY waits for.
        blocks = bool(build_age is not None and age + 1.0 >= float(build_age))
        blockers.append({
            "pid": act["pid"],
            "application_name": act.get("application_name"),
            "state": act.get("state"),
            "xact_age_s": _round(age),
            "xact_start": act.get("xact_start"),
            "wait_event_type": act.get("wait_event_type"),
            "wait_event": act.get("wait_event"),
            "query": (act.get("query") or "")[:160],
            "is_hold": act["pid"] == hold_pid,
            "blocks_build": blocks,
        })
    blockers.sort(key=lambda b: b["xact_age_s"] or 0, reverse=True)
    return blockers


def _build_index_view(index: dict | None, build: dict | None,
                      drop: dict | None, blockers: list[dict]) -> dict:
    base = {
        "name": INDEX_NAME,
        "table": TABLE_NAME,
        "exists": bool(index),
        "valid": bool(index and index["valid"]),
        "ready": bool(index and index["ready"]),
        "unique": bool(index and index["unique"]),
        "definition": index["definition"] if index else None,
        "size_pretty": index["size_pretty"] if index else None,
        "size_bytes": index["size_bytes"] if index else None,
    }

    relevant_blockers = [b for b in blockers if b["blocks_build"]]
    if build is not None:
        phase = "waiting_old_tx" if relevant_blockers else "building"
    elif drop is not None:
        phase = "cleaning"
    elif index is not None and index["valid"] and index["ready"]:
        phase = "ready"
    elif index is not None:
        phase = "invalid"
    else:
        phase = "absent"

    labels = {
        "absent": "索引不存在 · 可发起创建",
        "building": "构建中（CREATE INDEX CONCURRENTLY）",
        "waiting_old_tx": "构建中 · 正在等待旧事务结束（新订单仍可提交）",
        "cleaning": "正在清理无效索引（DROP INDEX CONCURRENTLY）",
        "invalid": "构建已取消/失败 · 存在无效索引残留，需先清理",
        "ready": "索引可用 · 创建成功",
    }
    base["phase"] = phase
    base["phase_label"] = labels[phase]
    base["relevant_blocker_count"] = len(relevant_blockers)
    return base


def _session_view(act: dict) -> dict:
    return {
        "pid": act["pid"],
        "application_name": act.get("application_name"),
        "state": act.get("state"),
        "query": act.get("query"),
        "query_age_s": _round(act.get("query_age_s")),
        "xact_age_s": _round(act.get("xact_age_s")),
        "query_start": act.get("query_start"),
        "wait_event_type": act.get("wait_event_type"),
        "wait_event": act.get("wait_event"),
    }


def _round(v, nd=2):
    if v is None:
        return None
    return round(float(v), nd)
