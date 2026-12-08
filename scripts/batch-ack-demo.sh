#!/usr/bin/env bash
# 演示“查组 -> 再报送 -> 按批确认”完整链路。
# 前提：服务已启动（docker compose up -d --build，或本地自测环境）。
# 用法：bash scripts/batch-ack-demo.sh [BASE_URL]
set -euo pipefail

BASE="${1:-http://localhost:8000}"
ROOM="${ROOM:-R-DEMO}"

echo "== 1) 报送 3 条同特征告警（source/severity/message 相同） =="
for i in 1 2 3; do
  curl -s -X POST "$BASE/alerts" -H 'Content-Type: application/json' \
    -d "{\"room_id\":\"$ROOM\",\"source\":\"temp-01\",\"severity\":\"critical\",\"message\":\"温度过高\"}" | jq -c .data
done

echo "== 2) 查告警组：同特征归为一组，拿到确认批号 =="
RESP=$(curl -s "$BASE/rooms/$ROOM/groups")
echo "$RESP" | jq .
BATCH=$(echo "$RESP" | jq -r '.groups[0].batch_id')
echo "确认批号: $BATCH"

echo "== 3) 查组之后再报送 1 条同特征告警（不应被本批确认） =="
NEW=$(curl -s -X POST "$BASE/alerts" -H 'Content-Type: application/json' \
  -d "{\"room_id\":\"$ROOM\",\"source\":\"temp-01\",\"severity\":\"critical\",\"message\":\"温度过高\"}")
echo "$NEW" | jq -c .data
NEW_ID=$(echo "$NEW" | jq -r .data.id)

echo "== 4) 凭批号一次确认整组（查组时看到的 3 条） =="
curl -s -X POST "$BASE/batches/$BATCH/ack" -H 'Content-Type: application/json' \
  -d '{"operator":"oncall"}' | jq .

echo "== 5) 再查待处理列表：只剩查组后新报送的那条（id=$NEW_ID） =="
curl -s "$BASE/rooms/$ROOM/pending" | jq .
