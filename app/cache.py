"""待处理告警的 UNLOGGED 缓存：查询、回源与重建。

并发约定（详见 README“并发正确性”）：
- 写入侧由触发器实时维护缓存（报送插入、确认删除）。
- 重建采用“先复制后清理”，整个过程不阻塞报送/确认；
  重建期间的新告警靠触发器保留，已确认告警靠末尾清理剔除。
- 重建标记存于同样 UNLOGGED 的 cache_meta，崩溃后与缓存一起消失，
  查询自动回退原表，绝不会因脏元数据漏掉告警。
"""
from __future__ import annotations

import logging
import threading

from psycopg.errors import DeadlockDetected, SerializationFailure

from .db import get_pool

log = logging.getLogger("alerts.cache")

# 进程内去重，避免同一机房在单实例内被重复提交重建
_inflight: set[str] = set()
_inflight_lock = threading.Lock()


def _query_cache(conn, room_id: str) -> dict | None:
    meta = conn.execute(
        "SELECT rebuilding FROM cache_meta WHERE room_id = %s",
        [room_id],
    ).fetchone()
    if meta is None:
        return None  # 该机房没有缓存（从未重建或崩溃后被清空）
    rows = conn.execute(
        """
        SELECT alert_id, source, severity, message, created_at
          FROM pending_alert_cache
         WHERE room_id = %s
         ORDER BY alert_id
        """,
        [room_id],
    ).fetchall()
    return {
        "room_id": room_id,
        "source": "cache",
        "rebuilding": meta["rebuilding"],
        "count": len(rows),
        "alerts": rows,
    }


def _query_table(conn, room_id: str) -> dict:
    rows = conn.execute(
        """
        SELECT id AS alert_id, source, severity, message, created_at
          FROM alerts
         WHERE room_id = %s AND status = 'pending'
         ORDER BY id
        """,
        [room_id],
    ).fetchall()
    return {
        "room_id": room_id,
        "source": "table",
        "rebuilding": False,
        "count": len(rows),
        "alerts": rows,
    }


def query_pending(room_id: str) -> dict:
    """查待处理告警：命中缓存走缓存，否则回原表并异步重建缓存。"""
    pool = get_pool()
    with pool.connection() as conn:
        cached = _query_cache(conn, room_id)
        if cached is not None:
            return cached
        result = _query_table(conn, room_id)

    # 回源后异步补建缓存（含“确实没有待处理告警”的空列表）
    trigger_rebuild(room_id)
    return result


def rebuild_room(room_id: str) -> bool:
    """同步重建单个机房缓存。返回 True 表示本次实际执行了重建。"""
    pool = get_pool()
    with pool.connection() as conn:
        # autocommit 连接上显式开事务
        with conn.transaction():
            claimed = conn.execute(
                """
                INSERT INTO cache_meta (room_id, rebuilding, rebuilt_at)
                VALUES (%s, TRUE, now())
                ON CONFLICT (room_id) DO UPDATE
                    SET rebuilding = TRUE,
                        rebuilt_at = now()
                  WHERE cache_meta.rebuilding IS NOT TRUE
                RETURNING room_id
                """,
                [room_id],
            ).fetchone()
            if claimed is None:
                log.info("room %s rebuild already in progress, skip", room_id)
                return False

            # 1) 复制当前全部待处理告警；ON CONFLICT 兜住重建期间触发器已插入的新告警。
            #    FOR UPDATE 锁住这些行，与并发确认操作排队，杜绝幽灵行。
            conn.execute(
                """
                INSERT INTO pending_alert_cache
                    (room_id, alert_id, source, severity, message, created_at)
                SELECT room_id, id, source, severity, message, created_at
                  FROM alerts
                 WHERE room_id = %(room)s AND status = 'pending'
                 FOR UPDATE
                ON CONFLICT (room_id, alert_id) DO NOTHING
                """,
                {"room": room_id},
            )

            # 2) 清理陈旧行：重建窗口内被确认的告警、以及不再属于待处理集的行。
            #    本语句使用 READ COMMITTED 的最新快照，窗口内新报送的告警仍在待处理集，不会被误删。
            conn.execute(
                """
                DELETE FROM pending_alert_cache c
                 WHERE c.room_id = %(room)s
                   AND NOT EXISTS (
                        SELECT 1 FROM alerts a
                         WHERE a.id = c.alert_id
                           AND a.room_id = %(room)s
                           AND a.status = 'pending'
                   )
                """,
                {"room": room_id},
            )

            conn.execute(
                "UPDATE cache_meta SET rebuilding = FALSE, rebuilt_at = now() "
                "WHERE room_id = %s",
                [room_id],
            )
    log.info("room %s cache rebuilt", room_id)
    return True


def _rebuild_with_retry(room_id: str) -> None:
    for attempt in range(3):
        try:
            rebuild_room(room_id)
            return
        except (DeadlockDetected, SerializationFailure) as exc:
            log.warning("rebuild room %s attempt %d failed: %s", room_id, attempt, exc)
    log.error("rebuild room %s gave up after retries", room_id)


def _worker(room_id: str) -> None:
    try:
        _rebuild_with_retry(room_id)
    finally:
        with _inflight_lock:
            _inflight.discard(room_id)


def trigger_rebuild(room_id: str) -> bool:
    """异步触发重建；已有同机房任务在跑则跳过。返回是否新提交了任务。"""
    with _inflight_lock:
        if room_id in _inflight:
            return False
        _inflight.add(room_id)
    threading.Thread(
        target=_worker, args=(room_id,), name=f"rebuild-{room_id}", daemon=True
    ).start()
    return True
