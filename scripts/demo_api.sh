#!/usr/bin/env bash
# /docs 演示的命令行版：批量快进、跨截止轮、多轮+发版互斥、批量后续发。
# 前置：docker compose up --build   （或 PYTHONPATH=. uvicorn app.main:app --port 8000）
# 用法：bash scripts/demo_api.sh [BASE_URL]
set -u
B="${1:-http://localhost:8000}"
PY="${PYTHON:-python3}"

echo "### 0. 健康检查与 /docs"; curl -fsS "$B/healthz"; echo; curl -fsS -o /dev/null -w "GET /docs -> %{http_code}\n" "$B/docs"

echo; echo "### 场景一：旧端长期不发版，一次批量跑过整个交接窗口（100000 个无发布轮）"
echo "配置：当前2/目标5，旧端第3轮起可退出，最晚第50000轮接管，不允许强制"
curl -fsS -X PUT "$B/config" -H 'Content-Type: application/json' \
  -d '{"current_replicas":2,"target_replicas":5,"old_exit_round":3,"takeover_deadline_round":50000,"force_allowed":false}' \
  -o /dev/null -w "PUT /config -> %{http_code}\n"
echo "POST /rounds/advance {\"rounds\":100000}（只返回末轮记录）:"
curl -fsS -X POST "$B/rounds/advance" -H 'Content-Type: application/json' \
  -d '{"rounds":100000}' | "$PY" -c 'import json,sys; r=json.load(sys.stdin); print("  末轮 round =", r["round"], "| timed_out =", r["timed_out"], "| 末轮事件数 =", len(r["events"]))'
echo "查第 50000 轮（逾期撤权实际发生轮）:"
curl -fsS "$B/rounds/50000" | "$PY" -c '
import json,sys
r=json.load(sys.stdin)
for e in r["events"]:
    if e["action"] in ("exit-replicas-management","takeover-timeout"):
        print("  -", e["action"], e.get("result",""), "|", e["detail"][:80])'
echo "GET /takeover:"; curl -fsS "$B/takeover" | "$PY" -c 'import json,sys; t=json.load(sys.stdin); print("  ", t["note"], "| owners:", t["replicas_owners"])'
echo "GET /metrics（SSA 调用量与历史压缩）:"; curl -fsS "$B/metrics" | "$PY" -c "import json,sys; m=json.load(sys.stdin); h=m['history']; print('   ssa_apply_calls=%s logical_rounds=%s segments=%s stored_json_bytes=%s' % (m['ssa_apply_calls'], h['logical_rounds'], h['segments'], h['stored_json_bytes']))"

echo; echo "### 场景二：平滑交接（单步前缀发同值）-> 批量 -> 批量后续发"
curl -fsS -X PUT "$B/config" -H 'Content-Type: application/json' \
  -d '{"current_replicas":2,"target_replicas":5,"old_exit_round":2,"takeover_deadline_round":6,"force_allowed":false}' \
  -o /dev/null -w "PUT /config -> %{http_code}\n"
curl -fsS -X POST "$B/rounds/advance" -H 'Content-Type: application/json' -d '{}' \
  | "$PY" -c 'import json,sys; r=json.load(sys.stdin); e=r["events"][0]; print("r1 单步: 新端 apply ->", e["result"], e["conflicts"], "| replicas =", r["spec"]["replicas"])'
curl -fsS -X POST "$B/rounds/advance" -H 'Content-Type: application/json' \
  -d '{"old_release":{"image":"app:v2","replicas":5}}' \
  | "$PY" -c 'import json,sys; r=json.load(sys.stdin); print("r2 单步: 旧端发布 app:v2+replicas5 -> image", r["spec"]["image"], "replicas", r["spec"]["replicas"], "| 退出顺延")'
curl -fsS -X POST "$B/rounds/advance" -H 'Content-Type: application/json' -d '{"rounds":50}' \
  | "$PY" -c 'import json,sys; r=json.load(sys.stdin); print("批量50轮后末轮 =", r["round"], "| takeover_round =", r["takeover_round"], "| owners =", r["owners"]["spec.replicas"])'
curl -fsS "$B/rounds/3" | "$PY" -c 'import json,sys; r=json.load(sys.stdin); print("GET /rounds/3 -> actions:", [e["action"] for e in r["events"]])'
curl -fsS -X POST "$B/rounds/advance" -H 'Content-Type: application/json' \
  -d '{"old_release":{"image":"app:v3"}}' \
  | "$PY" -c 'import json,sys; r=json.load(sys.stdin); print("批量后续发 app:v3 -> round", r["round"], "image =", r["spec"]["image"], "| replicas owners =", r["owners"]["spec.replicas"])'

echo; echo "### 场景三：多轮 + 发版互斥（409，不推进）"
code=$(curl -s -o /tmp/demo_reject.json -w "%{http_code}" -X POST "$B/rounds/advance" \
  -H 'Content-Type: application/json' -d '{"rounds":3,"old_release":{"image":"app:v4"}}')
echo "POST {rounds:3, old_release} -> HTTP $code"; cat /tmp/demo_reject.json | "$PY" -c 'import json,sys; print("  detail:", json.load(sys.stdin)["detail"])'
curl -fsS "$B/state" | "$PY" -c 'import json,sys; print("  当前 round 仍为", json.load(sys.stdin)["round"], "（请求未推进）")'

echo; echo "### 完成。浏览器打开 $B/docs 可交互式复现以上全部操作。"
