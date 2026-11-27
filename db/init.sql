-- ============================================================================
-- 订单库初始化：示例订单 + 运维辅助表
-- 注意：故意不创建 idx_orders_created_at —— 它由操作页在线发起。
-- 该脚本只在 postgres 数据卷首次初始化时执行。
-- ============================================================================

CREATE TABLE IF NOT EXISTS orders (
    id            BIGSERIAL PRIMARY KEY,
    order_no      TEXT NOT NULL UNIQUE,
    customer_name TEXT NOT NULL,
    amount        NUMERIC(12, 2) NOT NULL DEFAULT 0,
    status        TEXT NOT NULL DEFAULT 'created',
    remark        TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 20 万条示例订单，created_at 均匀散布在过去 365 天。
INSERT INTO orders (id, order_no, customer_name, amount, status, created_at)
SELECT
    g,
    'SO' || lpad(g::text, 12, '0'),
    (ARRAY[
        '北京朝阳门店', '上海浦东客户', '深圳南山买家', '杭州西湖电商',
        '广州天河批发', '成都武侯零售', '武汉洪山用户', '南京鼓楼订单',
        '西安雁塔采购', '苏州工业园客户'
    ])[1 + (g % 10)],
    round((10 + random() * 1990)::numeric, 2),
    (ARRAY['created', 'paid', 'shipped', 'done'])[1 + (g % 4)],
    now() - ((random() * 365)::int * INTERVAL '1 day')
          - (random() * INTERVAL '18 hours')
FROM generate_series(1, 200000) AS g;

SELECT setval(pg_get_serial_sequence('orders', 'id'),
              (SELECT max(id) FROM orders));

ANALYZE orders;

-- ----------------------------------------------------------------------------
-- 运维辅助表（Web/Worker 启动时也会 IF NOT EXISTS 兜底创建）
-- ----------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS ops_command (
    id           BIGSERIAL PRIMARY KEY,
    cmd          TEXT NOT NULL,
    params       JSONB NOT NULL DEFAULT '{}'::jsonb,
    status       TEXT NOT NULL DEFAULT 'queued', -- queued|running|done|failed|canceled
    result       JSONB,
    error        TEXT,
    backend_pid  INTEGER,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at   TIMESTAMPTZ,
    finished_at  TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS ops_hold (
    id            INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    backend_pid   INTEGER,
    backend_start TIMESTAMPTZ,
    order_id      BIGINT,
    order_no      TEXT,
    amount        NUMERIC(12, 2),
    customer_name TEXT,
    started_at    TIMESTAMPTZ,
    status        TEXT NOT NULL DEFAULT 'none', -- none|open|committed|rolled_back|lost
    finished_at   TIMESTAMPTZ
);
INSERT INTO ops_hold (id, status) VALUES (1, 'none')
ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS ops_meta (
    key        TEXT PRIMARY KEY,
    value      JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ----------------------------------------------------------------------------
-- 订单发号状态（单行）。floor_no = 值班员登记的发号下限，只会升高；
-- last_no = 已发出的最大号。两者都持久化，重启后照常显示并使用。
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ops_order_number (
    id               SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    floor_no         BIGINT NOT NULL DEFAULT 0
                     CHECK (floor_no BETWEEN 0 AND 999999999999),
    last_no          BIGINT NOT NULL DEFAULT 0
                     CHECK (last_no BETWEEN 0 AND 999999999999),
    floor_updated_at TIMESTAMPTZ,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 首次初始化：从库中已有 SO 号取最大值作为 last_no，避免重复发号。
-- 注意示例数据最大单号就是 SO000000200000，若真实回单号更大，请在运维页登记发号下限。
INSERT INTO ops_order_number (id, floor_no, last_no)
SELECT 1, 0,
       (SELECT COALESCE(max(substring(order_no FROM 3)::BIGINT), 0)
          FROM orders WHERE order_no ~ '^SO[0-9]{12}$')
ON CONFLICT (id) DO NOTHING;
