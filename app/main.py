"""值班台告警 API：报送、确认、按机房查待处理、告警组/按批确认、缓存重建。"""
from __future__ import annotations

import logging
from typing import Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from . import batches, cache
from .db import get_pool, init_schema

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("alerts.api")

app = FastAPI(title="值班台告警服务", version="1.0.0")


class AlertIn(BaseModel):
    room_id: str = Field(min_length=1, max_length=64)
    source: str = Field(min_length=1, max_length=128)
    severity: Literal["info", "warning", "critical"]
    message: str = Field(min_length=1, max_length=2000)


class AckIn(BaseModel):
    operator: str | None = Field(default=None, max_length=64)


@app.on_event("startup")
def _startup() -> None:
    init_schema()
    log.info("schema ready")


@app.get("/health")
def health() -> dict:
    with get_pool().connection() as conn:
        conn.execute("SELECT 1").fetchone()
    return {"status": "ok"}


@app.post("/alerts", status_code=201)
def create_alert(body: AlertIn) -> dict:
    sql = """
        INSERT INTO alerts (room_id, source, severity, message)
        VALUES (%(room_id)s, %(source)s, %(severity)s, %(message)s)
        RETURNING id, room_id, source, severity, message, status, created_at
    """
    params = body.model_dump()
    with get_pool().connection() as conn:
        row = conn.execute(sql, params).fetchone()
    return {"data": row}


@app.post("/alerts/{alert_id}/ack")
def ack_alert(alert_id: int, body: AckIn) -> dict:
    with get_pool().connection() as conn:
        row = conn.execute(
            """
            UPDATE alerts
               SET status = 'acked', acked_at = now()
             WHERE id = %s AND status = 'pending'
            RETURNING id, room_id, source, severity, message, status,
                      created_at, acked_at
            """,
            [alert_id],
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="alert not found or already acked")
    return {"data": row, "operator": body.operator}


@app.get("/rooms/{room_id}/pending")
def list_pending(room_id: str) -> dict:
    """待处理告警。source=cache 表示来自 UNLOGGED 缓存，table 表示回原表。"""
    return cache.query_pending(room_id)


@app.get("/rooms/{room_id}/groups")
def list_groups(room_id: str) -> dict:
    """按机房查告警组：同 source/severity/message 的待处理告警归一组。

    每组返回条数、最新报送时间与确认批号；批号绑定查组时刻的告警快照。
    """
    return batches.create_groups(room_id)


@app.post("/batches/{batch_id}/ack")
def ack_batch(batch_id: UUID, body: AckIn) -> dict:
    """凭批号确认整组告警：跳过已逐条确认的；单事务，失败不部分生效。"""
    result = batches.ack_batch(batch_id, body.operator)
    if result is None:
        raise HTTPException(status_code=404, detail="batch not found")
    return result


@app.post("/rooms/{room_id}/rebuild")
def rebuild(room_id: str) -> dict:
    """显式重建某机房缓存（同步执行，便于运维确认结果）。"""
    ran = cache.rebuild_room(room_id)
    return {"room_id": room_id, "rebuilt": ran, "note": "already in progress" if not ran else "done"}
