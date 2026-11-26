# 订单库 `created_at` 在线补索引运维台（Flask + PostgreSQL + Docker Compose）

给 `orders.created_at` 补一个 B-tree 索引，但**接单不能停**：使用
`CREATE INDEX CONCURRENTLY`，构建等待旧事务期间，新订单在独立事务中依然立即提交。
页面支持暂留/提交/回滚一笔订单事务、另开事务写入订单，以及发起、取消、清理、重试建索引。

## 一键启动

```bash
docker compose up -d --build
```

打开 <http://localhost:8000>（宿主机端口可用 `WEB_PORT=8080 docker compose up -d` 覆盖）。

- Web（Flask + gunicorn）：<http://localhost:8000>
- PostgreSQL：compose 内网 `db:5432`；宿主机映射在 `127.0.0.1:15432`（可用 `DB_PORT` 覆盖），
  账号/密码/库：`orders / orders / ordersdb`
- 示例数据：200,000 条订单（首次初始化时写入），**默认没有** `idx_orders_created_at`

查看数据库实况：

```bash
docker compose exec db psql -U orders -d ordersdb -c "\d orders"
docker compose exec db psql -U orders -d ordersdb -c \
  "SELECT c.relname, i.indisvalid, i.indisready
     FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid
    WHERE c.relname='idx_orders_created_at';"
```

## 推荐验收路径（对应需求）

1. **暂留事务**：点「开启事务并写入订单（暂不提交）」。页面显示该后端 PID、
   `idle in transaction`、事务持续时长和暂留订单号。
2. **另开事务写订单**：点「另开事务写入并提交一笔订单」，立即返回提交耗时（毫秒级），
   最近订单表刷新；可连点多次。
3. **发起建索引**：点「发起建索引」。因为存在比构建语句更老的暂留事务，状态进入
   **“构建中 · 正在等待旧事务结束”**，下方“旧事务 / 锁等待实况”列出阻挡 PID。
4. **重复发起沿用在途构建**：等待期间再点「再次发起（沿用在途构建）」，
   后端不会启动第二个 `CREATE INDEX`，而是返回同一个在途 PID / 命令。
5. **构建等待时新订单照提**：此时再点「另开事务写入并提交一笔订单」，依然成功。
6. **取消**：点「取消构建」（调用 `pg_cancel_backend(pid)`）。
   PostgreSQL 会留下 `indisvalid=false, indisready=false` 的**无效索引残留**，
   页面变为红色“存在无效索引残留，需先清理”。
7. **清理后才能重试**：残留状态下「重试建索引」被禁用，服务端 `/api/index/retry`
   也会以 `409 CLEANUP_REQUIRED` 拒绝。点「清理无效索引」执行
   `DROP INDEX CONCURRENTLY`（不阻塞新订单写入）。
   - 如果第 1 步的暂留事务仍开着，清理同样会等待它结束；在页面上点
     「提交暂留订单」或「回滚暂留订单」后，清理会自动完成。
   - 清理完成、索引从 `pg_index` 消失后，「重试建索引」解锁；点击后很快成功，
     状态变绿“索引可用 · 创建成功”。
8. **重启 web 按数据库实况显示**：

   ```bash
   docker compose restart web
   ```

   Web 是无状态的，索引状态每次都从 `pg_index` / `pg_stat_activity` 对账：
   - 已可用的索引 → 保留并显示“成功”，不会重复创建或删除；
   - 正在构建（`pg_stat_activity` 有活动的 `CREATE INDEX CONCURRENTLY` 会话）→
     显示“构建中”，清理按钮禁用，服务端清理接口返回 `409 BUILD_IN_PROGRESS`，
     **绝不会把正在构建的无效中间态索引当残留清掉**；
   - 无活动会话但 `indisvalid=false` → 才认定为取消/失败后的残留，允许清理。

   暂留事务和构建连接由独立的 `worker` 服务持有，因此只 `restart web` 时，
   暂留事务不会断、构建不会停，刷新后 PID 保持不变。

## 架构

```
浏览器 ──> web (Flask/gunicorn, 无状态)
              │  读：pg_index / pg_stat_activity / ops_*
              │  写：ops_command + NOTIFY
              v
          PostgreSQL 16  <──轮询/NOTIFY── worker（持有暂留事务、CIC 构建、清理连接）
```

- `app/web.py`：页面与 JSON API、状态对账入口、直接提交的短事务订单。
- `app/common.py`：**数据库实况 → 统一状态** 的对账逻辑（phase 判定、阻挡事务识别）。
- `app/worker.py`：执行 `hold_begin/commit/rollback`、`index_create`、`index_cleanup`。
- `db/init.sql`：`orders` 示例数据与 `ops_command / ops_hold / ops_meta` 辅助表。

状态阶段 `phase`：`absent | building | waiting_old_tx | cleaning | invalid | ready`。

## JSON API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 操作页 |
| GET | `/api/health` | 健康检查 |
| GET | `/api/status` | 数据库实况全量状态（索引/构建会话/暂留事务/阻挡者/操作记录） |
| POST | `/api/hold/begin` | 开启事务并写入一笔订单，保持不提交（由 worker 持有） |
| POST | `/api/hold/commit` | 提交暂留订单，旧事务结束 |
| POST | `/api/hold/rollback` | 回滚暂留订单 |
| POST | `/api/orders` | **另开新事务**写入并立即提交一笔订单 |
| POST | `/api/index/create` | 发起 CIC；构建中重复调用返回 `reused:true` |
| POST | `/api/index/retry` | 重试；残留未清理时 `409 CLEANUP_REQUIRED` |
| POST | `/api/index/cancel` | `pg_cancel_backend` 取消在途构建 |
| POST | `/api/index/cleanup` | 清理无效索引；构建中 `409 BUILD_IN_PROGRESS`，有效索引 `409 INDEX_VALID` |

## 为什么取消/失败后会有无效索引？

`CREATE INDEX CONCURRENTLY` 分多个阶段并提前提交目录项，构建期间索引就是
`indisvalid=false`。一旦语句被取消或失败，PostgreSQL **不会自动删除**这个索引，
它会作为 invalid index 残留，且同名索引无法直接重建，必须先
`DROP INDEX` / `DROP INDEX CONCURRENTLY`。本项目的“残留”判定额外要求
`pg_stat_activity` 中不存在活动的建索引会话，避免把“正在构建的中间态”误清。

## 不用 Docker 的本地开发（可选）

需要本机 PostgreSQL 15+：

```bash
psql -c "CREATE USER orders WITH PASSWORD 'orders' SUPERUSER;"
psql -c "CREATE DATABASE ordersdb OWNER orders;"
psql -U orders -d ordersdb -f db/init.sql

cd app
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export DATABASE_URL='postgresql://orders:orders@127.0.0.1:5432/ordersdb'
python worker.py &     # 执行器
python web.py          # http://127.0.0.1:8000
```
