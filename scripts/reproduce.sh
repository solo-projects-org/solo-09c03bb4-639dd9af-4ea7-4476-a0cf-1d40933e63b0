#!/usr/bin/env bash
# =============================================================================
# 可重现的“补报前后”核算 API 走查脚本（curl + 标准库 python3）。
#
# 用法：
#   1) 先启动服务：docker compose up -d --build
#      或本地：  DB_PATH=./data/accounting.db ENABLE_DEMO_ENDPOINTS=1 \
#                .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
#   2) bash scripts/reproduce.sh
#      可选 BASE_URL=http://127.0.0.1:8000
#
# 脚本会先调用 /admin/load-demo 重置为固定示范数据，然后按顺序执行：
#   补报前(待核) -> 补报 11 点 -> 补报后(净削减 43)
#   -> 更正 10 点(临时生效,净 53) -> 复核退回(还原,净 43)
#   -> 更正 12 点并通过(净 38)
#   -> PARK-02 三种恢复期截断 -> PARK-03 基准日不足(待核) -> 核算留痕
# 每个响应原样保存到 docs/reproduce-output/<编号>-<名称>.json，
# 最后由 scripts/verify_reproduce.py 对关键数字做断言。
# =============================================================================
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="${ROOT_DIR}/docs/reproduce-output"
JGET="python3 ${ROOT_DIR}/scripts/jget.py"
mkdir -p "${OUT_DIR}"

# call <输出文件名> <METHOD> <path> [JSON body]
call() {
  local name="$1"; local method="$2"; local path="$3"; local body="${4:-}"
  local out="${OUT_DIR}/${name}.json"
  echo
  echo "────────────────────────────────────────────────────────────────────────"
  echo "▶ REQUEST  ${method} ${BASE_URL}${path}"
  if [[ -n "${body}" ]]; then
    echo "  BODY     ${body}"
  fi
  local args=(-sS -X "${method}" "${BASE_URL}${path}" -H 'Content-Type: application/json')
  if [[ -n "${body}" ]]; then
    args+=(--data "${body}")
  fi
  # 原样保存响应体，再美化打印
  curl "${args[@]}" > "${out}"
  echo "  RESPONSE (saved: docs/reproduce-output/${name}.json):"
  python3 -m json.tool "${out}" || cat "${out}"
}

echo "================================================================"
echo " 园区削峰核算 —— 补报前后可重现走查"
echo " BASE_URL = ${BASE_URL}"
echo " OUT_DIR  = ${OUT_DIR}"
echo "================================================================"

call 00-health GET /health

# 重置为固定示范场景（仅演示接口开启时可用）
call 01-load-demo POST /api/v1/admin/load-demo '{}'

MAIN="/api/v1/sites/PARK-01/activities/ACT-20261118-PARK01-MAIN/accounting"

# ① 补报前：活动日 11:00 小时缺实测 -> pending_verification，不出数
call 02-before-supplement GET "${MAIN}"

# ② 补报缺失的 11:00 小时电量 85 kWh
call 03-supplement-h11 POST /api/v1/readings '{
  "site_id": "PARK-01",
  "hour": "2026-11-18T11:00:00Z",
  "kwh": 85.0,
  "report_type": "supplement",
  "submitted_by": "reproduce-script",
  "note": "补报 2026-11-18 11:00 UTC 缺失小时电量"
}'

# ③ 补报后：削峰 65、反弹 22、净削减 43，附五个基准日
call 04-after-supplement GET "${MAIN}"

# ④ 更正 10:00 小时 70 -> 60：提交即作为当前已提交数据参与核算（净 53）
call 05-correct-h10 POST /api/v1/corrections '{
  "site_id": "PARK-01",
  "hour": "2026-11-18T10:00:00Z",
  "kwh": 60.0,
  "submitted_by": "operator-li",
  "note": "抄表复核：10 点电量疑似多计，申请更正"
}'
RID_H10="$(${JGET} "${OUT_DIR}/05-correct-h10.json" report.report_id)"
echo "  >> 更正单 report_id = ${RID_H10}"

call 06-during-correction GET "${MAIN}"

# ⑤ 复核退回该更正：仍按原数据（10 点 70）出数（净回到 43）
call 07-reject-h10 POST "/api/v1/reviews/${RID_H10}/reject" '{
  "reviewed_by": "reviewer-zhou",
  "reason": "复核退回：现场表计读数无误，维持原上报值 70 kWh"
}'

call 08-after-reject GET "${MAIN}"

# ⑥ 再更正 12:00 恢复小时 100 -> 105 并复核通过（反弹 27、净 38）
call 09-correct-h12 POST /api/v1/corrections '{
  "site_id": "PARK-01",
  "hour": "2026-11-18T12:00:00Z",
  "kwh": 105.0,
  "submitted_by": "operator-li",
  "note": "恢复期 12 点电量更正"
}'
RID_H12="$(${JGET} "${OUT_DIR}/09-correct-h12.json" report.report_id)"
echo "  >> 更正单 report_id = ${RID_H12}"

call 10-approve-h12 POST "/api/v1/reviews/${RID_H12}/approve" '{
  "reviewed_by": "reviewer-zhou",
  "note": "复核通过"
}'

call 11-after-approve GET "${MAIN}"

# ⑦ PARK-02：恢复期截断的三种情形
call 12-park02-morning GET /api/v1/sites/PARK-02/activities/ACT-20261119-PARK02-MORNING/accounting
call 13-park02-noon    GET /api/v1/sites/PARK-02/activities/ACT-20261119-PARK02-NOON/accounting
call 14-park02-night   GET /api/v1/sites/PARK-02/activities/ACT-20261119-PARK02-NIGHT/accounting

# ⑧ PARK-03：凑不齐 5 个基准日 -> 待核
call 15-park03-short-baseline GET /api/v1/sites/PARK-03/activities/ACT-20261118-PARK03-MAIN/accounting

# ⑨ 核算留痕与报数流水
call 16-runs-park01 GET '/api/v1/accounting/runs?site_id=PARK-01&limit=20'
call 17-reports-park01 GET '/api/v1/reports?site_id=PARK-01&limit=50'

echo
echo "================================================================"
echo " 关键数字断言（scripts/verify_reproduce.py）"
echo "================================================================"
python3 "${ROOT_DIR}/scripts/verify_reproduce.py" "${OUT_DIR}"

echo
echo "✅ 重现走查完成。响应证据目录：${OUT_DIR}"
