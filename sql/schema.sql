-- 告警主表（普通日志表，崩溃后数据不丢）
CREATE TABLE IF NOT EXISTS alerts (
    id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    room_id    TEXT NOT NULL,
    source     TEXT NOT NULL,
    severity   TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'critical')),
    message    TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'acked')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    acked_at   TIMESTAMPTZ
);

-- 按机房查待处理告警的局部索引
CREATE INDEX IF NOT EXISTS idx_alerts_room_pending
    ON alerts (room_id, id) WHERE status = 'pending';

-- 待处理告警缓存：UNLOGGED，数据库异常退出后自动被清空
CREATE UNLOGGED TABLE IF NOT EXISTS pending_alert_cache (
    room_id    TEXT NOT NULL,
    alert_id   BIGINT NOT NULL,
    source     TEXT NOT NULL,
    severity   TEXT NOT NULL,
    message    TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (room_id, alert_id)
);

-- 缓存元数据同样是 UNLOGGED：崩溃后与缓存内容一起消失，
-- 避免“缓存已空但元数据仍声称命中”而漏掉真实告警
CREATE UNLOGGED TABLE IF NOT EXISTS cache_meta (
    room_id     TEXT PRIMARY KEY,
    rebuilding  BOOLEAN NOT NULL DEFAULT FALSE,
    rebuilt_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 写入侧同步：报送即入缓存，确认即出缓存。
-- 与重建流程配合（ON CONFLICT DO NOTHING + 重建末尾清理），
-- 保证重建期间的新报送不丢、已确认不重现。
CREATE OR REPLACE FUNCTION fn_alerts_cache_sync() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.status = 'pending' THEN
            INSERT INTO pending_alert_cache
                (room_id, alert_id, source, severity, message, created_at)
            VALUES (NEW.room_id, NEW.id, NEW.source, NEW.severity,
                    NEW.message, NEW.created_at)
            ON CONFLICT (room_id, alert_id) DO NOTHING;
        END IF;
    ELSIF TG_OP = 'UPDATE' THEN
        IF OLD.status = 'pending' AND NEW.status = 'acked' THEN
            DELETE FROM pending_alert_cache
             WHERE room_id = NEW.room_id AND alert_id = NEW.id;
        END IF;
    END IF;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS trg_alerts_cache_sync ON alerts;
CREATE TRIGGER trg_alerts_cache_sync
    AFTER INSERT OR UPDATE ON alerts
    FOR EACH ROW EXECUTE FUNCTION fn_alerts_cache_sync();
