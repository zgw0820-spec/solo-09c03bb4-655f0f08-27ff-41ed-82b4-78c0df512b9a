#!/usr/bin/env bash
# 触发数据库“异常退出”：对 postgres 主进程发 SIGKILL（kill -9），
# 模拟掉电/崩溃，PostgreSQL 下次启动会执行崩溃恢复，并自动清空所有
# UNLOGGED 表（pending_alert_cache、cache_meta），普通表 alerts 不受影响。
set -euo pipefail

COMPOSE="docker compose"
if ! $COMPOSE version >/dev/null 2>&1; then
  COMPOSE="docker-compose"
fi

echo "== 当前缓存行数（崩溃前） =="
$COMPOSE exec -T db psql -U alert -d alerts -c \
  "SELECT (SELECT count(*) FROM pending_alert_cache) AS cache_rows,
          (SELECT count(*) FROM cache_meta)          AS meta_rows,
          (SELECT count(*) FROM alerts WHERE status='pending') AS pending_rows;"

echo "== 对 postgres 主进程发 SIGKILL =="
# 容器内 PID 1 即 postmaster；kill -9 使其异常退出，容器随之停止
$COMPOSE exec -T db sh -c 'kill -9 1' || true

echo "== 重新拉起数据库，PostgreSQL 自动崩溃恢复 =="
$COMPOSE up -d db

echo "== 等待就绪 =="
for i in $(seq 1 30); do
  if $COMPOSE exec -T db pg_isready -U alert -d alerts >/dev/null 2>&1; then
    echo "postgres ready"; break
  fi
  sleep 1
done

echo "== 崩溃恢复后：缓存已清空，原表告警仍在 =="
$COMPOSE exec -T db psql -U alert -d alerts -c \
  "SELECT (SELECT count(*) FROM pending_alert_cache) AS cache_rows,
          (SELECT count(*) FROM cache_meta)          AS meta_rows,
          (SELECT count(*) FROM alerts WHERE status='pending') AS pending_rows;"
