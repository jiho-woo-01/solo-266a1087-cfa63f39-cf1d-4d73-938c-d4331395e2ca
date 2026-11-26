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
"""


def ensure_schema(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(SCHEMA_SQL)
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
