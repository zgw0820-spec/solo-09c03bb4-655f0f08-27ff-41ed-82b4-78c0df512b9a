"""按机房告警组与按批确认。

核心语义：
- 查组即快照：查告警组时为每组生成确认批号，并把那一刻可见的待处理告警
  id 列表持久化到普通表 ack_batches。数据库异常重启后批号不失效，
  指向的告警集合也不变（显式 id 快照，而非 id 区间）。
- 查组之后才提交的告警不在快照内——哪怕它更早从序列拿到了告警号，
  按批确认也不会波及，仍保持待处理。
- 按批确认是单事务：任一步失败整体回滚，不存在部分生效；
  已逐条确认（或已被上一批确认）的告警自动跳过，重试安全幂等。
"""
from __future__ import annotations

import logging
import uuid

from psycopg.errors import DeadlockDetected, SerializationFailure

from .db import get_pool

log = logging.getLogger("alerts.batches")


def create_groups(room_id: str) -> dict:
    """查某机房待处理告警组：同 source/severity/message 归一组。

    单事务内先取一致快照，再为每组写入一条确认批（含告警 id 列表），
    返回条数、最新报送时间与确认批号。
    """
    pool = get_pool()
    with pool.connection() as conn:
        with conn.transaction():
            rows = conn.execute(
                """
                SELECT id, source, severity, message, created_at
                  FROM alerts
                 WHERE room_id = %s AND status = 'pending'
                 ORDER BY id
                """,
                [room_id],
            ).fetchall()

            groups: dict[tuple[str, str, str], list] = {}
            for row in rows:
                key = (row["source"], row["severity"], row["message"])
                groups.setdefault(key, []).append(row)

            out = []
            for (source, severity, message), items in groups.items():
                batch_id = uuid.uuid4()
                ids = [it["id"] for it in items]
                last_at = max(it["created_at"] for it in items)
                conn.execute(
                    """
                    INSERT INTO ack_batches
                        (id, room_id, source, severity, message,
                         alert_ids, alert_count, last_reported_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    [batch_id, room_id, source, severity, message,
                     ids, len(ids), last_at],
                )
                out.append({
                    "batch_id": batch_id,
                    "source": source,
                    "severity": severity,
                    "message": message,
                    "count": len(ids),
                    "last_reported_at": last_at,
                })
            # 最新报送时间近的组排前面，便于值班员先看最热的故障
            out.sort(
                key=lambda g: (g["last_reported_at"], g["source"], g["severity"], g["message"]),
                reverse=True,
            )
    log.info("room %s group snapshot: %d groups", room_id, len(out))
    return {"room_id": room_id, "count": len(out), "groups": out}


def _ack_batch_once(batch_id: uuid.UUID, operator: str | None) -> dict | None:
    """按批确认（单次尝试）。返回 None 表示批号不存在。"""
    pool = get_pool()
    with pool.connection() as conn:
        with conn.transaction():
            # 锁定批次行，串行化同一批号的并发确认
            batch = conn.execute(
                "SELECT * FROM ack_batches WHERE id = %s FOR UPDATE",
                [batch_id],
            ).fetchone()
            if batch is None:
                return None

            # 只确认快照内仍 pending 的告警；已逐条确认/已确认的自动跳过。
            # 触发器会同步把确认掉的告警从 UNLOGGED 缓存剔除。
            acked_rows = conn.execute(
                """
                UPDATE alerts
                   SET status = 'acked', acked_at = now()
                 WHERE id = ANY(%s) AND status = 'pending'
                RETURNING id
                """,
                [batch["alert_ids"]],
            ).fetchall()
            acked = len(acked_rows)
            skipped = len(batch["alert_ids"]) - acked

            conn.execute(
                """
                UPDATE ack_batches
                   SET acked_at = now(), acked_by = %s,
                       acked_total = acked_total + %s
                 WHERE id = %s
                """,
                [operator, acked, batch_id],
            )
    log.info("batch %s acked=%d skipped=%d", batch_id, acked, skipped)
    return {
        "batch_id": batch["id"],
        "room_id": batch["room_id"],
        "group": {
            "source": batch["source"],
            "severity": batch["severity"],
            "message": batch["message"],
        },
        "snapshot_count": batch["alert_count"],
        "acked": acked,
        "skipped_already_acked": skipped,
        "operator": operator,
    }


def ack_batch(batch_id: uuid.UUID, operator: str | None) -> dict | None:
    """按批确认，遇死锁/序列化冲突重试（单事务保证重试不产生部分生效）。"""
    for attempt in range(3):
        try:
            return _ack_batch_once(batch_id, operator)
        except (DeadlockDetected, SerializationFailure) as exc:
            log.warning("ack batch %s attempt %d failed: %s", batch_id, attempt, exc)
    # 多次冲突后向上抛 500；事务已回滚，不会留下部分确认
    raise RuntimeError(f"ack batch {batch_id} failed after retries")
