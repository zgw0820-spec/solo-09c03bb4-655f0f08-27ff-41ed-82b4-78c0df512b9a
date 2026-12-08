"""数据库连接池与初始化。"""
from __future__ import annotations

import os
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

DB_DSN = os.getenv(
    "DATABASE_URL",
    "postgresql://alert:alert@localhost:5432/alerts",
)

# 重建任务最多占用的连接数，池子要留有余量给报送/确认/查询
_pool: ConnectionPool | None = None


def get_pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        # open=True：构造时阻塞到 min_size 个连接就绪，失败直接抛错，无需再 wait()
        _pool = ConnectionPool(
            DB_DSN,
            min_size=2,
            max_size=20,
            timeout=30,
            kwargs={"row_factory": dict_row, "autocommit": True},
            open=True,
        )
    return _pool


def init_schema() -> None:
    schema = Path(__file__).resolve().parent.parent / "sql" / "schema.sql"
    with get_pool().connection() as conn:
        with conn.cursor() as cur:
            cur.execute(schema.read_text(encoding="utf-8"))
