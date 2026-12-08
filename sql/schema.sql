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

-- 确认批：查告警组那一刻的待处理告警快照。
-- 普通表（写 WAL）：数据库异常重启后批号仍然有效，
-- 且始终只对应查组时看到的那些告警 id（alert_ids 为显式快照，非 id 区间）。
CREATE TABLE IF NOT EXISTS ack_batches (
    id               UUID PRIMARY KEY,
    room_id          TEXT NOT NULL,
    source           TEXT NOT NULL,
    severity         TEXT NOT NULL,
    message          TEXT NOT NULL,
    alert_ids        BIGINT[] NOT NULL,          -- 查组快照：组内全部待处理告警 id
    alert_count      INT  NOT NULL,              -- = cardinality(alert_ids)，冗余便于展示
    last_reported_at TIMESTAMPTZ NOT NULL,       -- 组内最新报送时间
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    acked_at         TIMESTAMPTZ,                -- 最近一次按批确认时间
    acked_by         TEXT,                       -- 最近一次确认人
    acked_total      INT  NOT NULL DEFAULT 0     -- 累计确认条数（重试不重复计数）
);

CREATE INDEX IF NOT EXISTS idx_ack_batches_room
    ON ack_batches (room_id, created_at DESC);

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
