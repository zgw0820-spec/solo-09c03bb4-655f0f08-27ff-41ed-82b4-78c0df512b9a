#!/usr/bin/env bash
# 重建某机房缓存期间，持续向该机房报送/确认告警，验证不阻塞写入。
# 用法：scripts/rebuild-during-traffic.sh <ROOM_ID>
set -euo pipefail

ROOM="${1:-R-DEMO}"
BASE="${API_BASE:-http://localhost:8000}"

post() { curl -sS -X POST "$BASE$1" -H 'Content-Type: application/json' "${2:+--data $2}"; }

echo "== 触发 $ROOM 缓存重建（同步接口） =="
post "/rooms/$ROOM/rebuild" '{}'
echo

echo "== 重建后立即报送一条新告警 =="
NEW=$(post "/alerts" "{\"room_id\":\"$ROOM\",\"source\":\"script\",\"severity\":\"warning\",\"message\":\"during rebuild\"}")
echo "$NEW"
AID=$(echo "$NEW" | python3 -c 'import sys,json; print(json.load(sys.stdin)["data"]["id"])')

echo "== 立即确认该告警 =="
post "/alerts/$AID/ack" '{}'
echo

echo "== 查询待处理（观察 source 字段：cache / table） =="
curl -sS "$BASE/rooms/$ROOM/pending" | python3 -m json.tool
