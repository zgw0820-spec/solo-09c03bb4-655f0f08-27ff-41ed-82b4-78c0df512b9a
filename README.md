# 值班台告警服务

按机房（`room_id`）管理待处理告警的 HTTP 服务。

- **FastAPI** 提供报送、确认、查询、缓存重建 API
- **PostgreSQL 16** 持久化告警；待处理列表缓存在 **UNLOGGED 表**
- 数据库异常退出后缓存自动清空，库恢复读写后从原表回源，已提交的待处理告警不丢
- 重建某机房缓存期间，该机房仍可正常报送/确认；重建不丢新告警、不重现已确认告警
- 查询回包用 `source` 字段标明数据来自 `cache` 还是原表 `table`
- **Docker Compose** 一键启动

## 目录结构

```
app/                FastAPI 应用
  main.py           API 路由：报送/确认/查询/重建/健康检查
  db.py             psycopg 连接池与 schema 初始化
  cache.py          缓存查询、回源、重建（含并发与重试）
sql/schema.sql      原表、UNLOGGED 缓存表、元数据表、同步触发器
tests/selftest.py   端到端自测（自动起本地 PG + API，含 SIGKILL 崩溃恢复）
scripts/            崩溃触发与重建演示脚本
Dockerfile          API 镜像
docker-compose.yml  db(postgres:16) + api 两个服务
```

## 快速开始（Docker Compose）

```bash
docker compose up -d --build
docker compose ps          # 等待 db healthy、api 启动
curl -s http://localhost:8000/health
# 交互式文档：http://localhost:8000/docs
```

### API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/alerts` | 报送告警，201 返回告警（`status=pending`） |
| POST | `/alerts/{id}/ack` | 确认告警；重复确认/不存在返回 404 |
| GET | `/rooms/{room_id}/pending` | 查某机房待处理告警，回包带 `source` |
| POST | `/rooms/{room_id}/rebuild` | 同步重建该机房缓存 |
| GET | `/health` | 健康检查 |

### 使用示例

```bash
# 1. 报送两条 R-A 机房告警
curl -s -X POST http://localhost:8000/alerts -H 'Content-Type: application/json' \
  -d '{"room_id":"R-A","source":"temp-01","severity":"critical","message":"温度过高"}'
curl -s -X POST http://localhost:8000/alerts -H 'Content-Type: application/json' \
  -d '{"room_id":"R-A","source":"net-02","severity":"warning","message":"链路抖动"}'

# 2. 首次查询：该机房还没缓存 -> source=table，并自动异步补建缓存
curl -s http://localhost:8000/rooms/R-A/pending
# {"room_id":"R-A","source":"table","rebuilding":false,"count":2,"alerts":[...]}

# 3. 再次查询 -> source=cache
curl -s http://localhost:8000/rooms/R-A/pending
# {"room_id":"R-A","source":"cache","rebuilding":false,"count":2,"alerts":[...]}

# 4. 确认其中一条（用实际 id 替换 1）
curl -s -X POST http://localhost:8000/alerts/1/ack \
  -H 'Content-Type: application/json' -d '{"operator":"zhang"}'

# 5. 确认后缓存由触发器同步剔除，查询仍是 source=cache 且 count 减少
curl -s http://localhost:8000/rooms/R-A/pending

# 6. 确实没有待处理告警的机房也缓存空列表
curl -s http://localhost:8000/rooms/R-EMPTY/pending   # 首次 source=table,count=0
curl -s http://localhost:8000/rooms/R-EMPTY/pending   # 再次 source=cache,count=0
```

## 触发数据库异常退出与恢复验证

```bash
# 一键脚本：kill -9 数据库主进程 -> 重启 -> 对比崩溃前后行数
bash scripts/crash-db.sh
```

等价的手工命令：

```bash
# 崩溃前：确认缓存里有数据
docker compose exec db psql -U alert -d alerts -c \
  "SELECT count(*) AS cache_rows FROM pending_alert_cache;"

# 异常退出：对 postmaster 发 SIGKILL（容器内 PID 1）
docker compose exec db sh -c 'kill -9 1'

# 重新拉起，PostgreSQL 自动崩溃恢复（UNLOGGED 表被清空）
docker compose up -d db
docker compose exec db pg_isready -U alert -d alerts

# 恢复后验证：缓存 0 行，原表待处理告警仍在
docker compose exec db psql -U alert -d alerts -c \
  "SELECT (SELECT count(*) FROM pending_alert_cache) AS cache_rows,
          (SELECT count(*) FROM alerts WHERE status='pending') AS pending_rows;"
```

恢复后的 API 表现（无需重启 API；连接池会自动重连）：

```bash
# 首次查询：缓存已不存在 -> 回源原表，已提交的待处理告警照常返回
curl -s http://localhost:8000/rooms/R-A/pending
# {"room_id":"R-A","source":"table","rebuilding":false,"count":2,"alerts":[...]}

# 服务自动异步重建缓存，稍后再查 -> source=cache
curl -s http://localhost:8000/rooms/R-A/pending
# {"room_id":"R-A","source":"cache","rebuilding":false,"count":2,"alerts":[...]}

# 报送/确认链路不受影响
curl -s -X POST http://localhost:8000/alerts -H 'Content-Type: application/json' \
  -d '{"room_id":"R-A","source":"ups","severity":"info","message":"after recovery"}'
```

## 设计与并发正确性

### 表结构（`sql/schema.sql`）

- `alerts`：普通日志表，存全部告警与状态（`pending` / `acked`），崩溃不丢。
- `pending_alert_cache`：**UNLOGGED**，按 `(room_id, alert_id)` 组织待处理列表；异常退出后由 PostgreSQL 自动截断。
- `cache_meta`：同样 **UNLOGGED**，记录每个机房是否有缓存、是否在重建。与缓存内容同生共死，避免崩溃后“缓存空了但元数据还声称命中”而漏告警。
- `alerts` 上的行级触发器：
  - 插入 `pending` 告警 → 同步写入缓存（`ON CONFLICT DO NOTHING`）；
  - `pending → acked` 更新 → 同步删除缓存行。

### 查询路径

1. 查 `cache_meta`：无记录说明该机房无缓存（从未重建或刚崩溃恢复）→ 查原表，返回 `source=table`，并异步触发一次缓存重建（空机房也会写入空列表缓存）。
2. 有记录 → 直接读 UNLOGGED 缓存，返回 `source=cache`，并带 `rebuilding` 标记。

### 重建为什么不阻塞写入、不丢新告警、不重现已确认

重建是一个短事务，全程**不锁机房、不锁表、不调用 `TRUNCATE`**，报送与确认走的是普通行写入，随时可执行：

1. 置 `cache_meta.rebuilding=true`（带条件的 upsert，并发重建只放行一个）。
2. 把原表当前待处理行 `SELECT ... FOR UPDATE` 后插入缓存，`ON CONFLICT DO NOTHING`：
   - 重建期间**新报送**的告警由触发器先行写入缓存，插入冲突时保留触发器写入的那份，不丢；
   - `FOR UPDATE` 与并发确认在同一行上排队，不会把“已确认”的行复制进缓存。
3. 末尾按“原表中已不存在于待处理集”删除缓存陈旧行（READ COMMITTED 最新快照）：
   - 重建窗口内被**确认**的告警在此被剔除，不会重现；
   - 窗口内新报送且仍 pending 的告警不在删除集合内，不会被误删。
4. 置 `rebuilding=false`。

因此重建窗口内的所有写入最终都与原表严格一致；自测用 8 线程混合报送/确认/重建压测验证了这一点。

### 崩溃恢复语义

- UNLOGGED 表不写 WAL，PostgreSQL 在崩溃恢复时自动清空它们——这是题目要求的“异常重启清空缓存”，无需应用侧清理。
- `alerts` 是普通表，已提交事务在恢复后完好。
- 缓存与元数据同时消失，查询自动回源原表并补建缓存，服务行为自洽。

## 本地自测

`tests/selftest.py` 会用免安装的本地 PostgreSQL 16 与 uvicorn 跑完整端到端流程（27 项断言）：

1. 报送/确认基础流程，缓存与原表一致性；
2. 空机房缓存空列表，且空缓存后新报送立即可见；
3. 显式重建的幂等性与数据一致；
4. **8 线程 × 120 次**混合报送/确认/重建并发压测（2 轮），逐机房比对缓存=原表；
5. **SIGKILL 杀掉 postgres 主进程**后重启：UNLOGGED 缓存/元数据被清空、原表告警完好、API 回源并自动重建、写入链路恢复；
6. 回包 `source` / `rebuilding` 字段正确。

```bash
# 需本机有 Python 3.11+；PG 二进制与 Python 依赖放在 .local/（git 已忽略）
python3 -I tests/selftest.py
```

最近一次实测结果：**27 通过，0 失败**（详见交付说明）。

## 配置

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql://alert:alert@localhost:5432/alerts` | 数据库 DSN，Compose 中指向 `db` 服务 |

## 已知限制 / 未完成事项

- 仅单实例 API 部署：重建去重是进程内的；多实例下靠 `cache_meta` 的条件 upsert 仍能保证正确性（同一机房只放行一个重建事务），但可能重复提交重建任务。
- 回源后的补建是“异步尽力而为”，失败会重试 3 次并记日志；失败期间查询持续回原表，正确性不受影响，只是下次仍不命中缓存。
- 未接入认证鉴权与操作审计；`operator` 仅记录在确认响应中、未落库。
- 未做分页/限流；当前按机房全量返回待处理告警。
- Compose 配置面向本地/演示环境，生产化（备份、资源限制、TLS、非超级用户）未包含。
