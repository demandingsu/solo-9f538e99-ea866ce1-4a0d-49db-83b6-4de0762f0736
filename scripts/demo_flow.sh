#!/usr/bin/env bash
# 单孔补取定位 —— 端到端流程演示脚本。
# 前置：服务已启动，例如
#   CORE_DB_PATH=/tmp/demo-core.db PYTHONPATH=/tmp/pydeps:/workspace \
#     python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000
# 或：docker compose up --build
# 用法：BASE=http://127.0.0.1:8000 bash scripts/demo_flow.sh
set -u

BASE="${BASE:-http://127.0.0.1:8000}"
PY="${PYTHON:-python3}"
TMP_RESP="$(mktemp)"
trap 'rm -f "$TMP_RESP"' EXIT

say() {
  echo
  echo "############################################################################"
  echo "# $*"
  echo "############################################################################"
}

# req <METHOD> <PATH> [JSON_BODY] [EXPECT_STATUS_HINT]
req() {
  local method="$1" path="$2" body="${3:-}" hint="${4:-}"
  echo
  echo ">>> ${method} ${path}${hint:+   [预期 ${hint}]}"
  if [ -n "$body" ]; then
    echo "--- 请求体 ---"
    printf '%s\n' "$body" | "$PY" -m json.tool 2>/dev/null || printf '%s\n' "$body"
    local code
    code="$(curl -sS -o "$TMP_RESP" -w '%{http_code}' \
      -X "$method" "${BASE}${path}" \
      -H 'Content-Type: application/json' \
      --data "$body")"
  else
    local code
    code="$(curl -sS -o "$TMP_RESP" -w '%{http_code}' \
      -X "$method" "${BASE}${path}")"
  fi
  echo "--- HTTP ${code} 响应 ---"
  "$PY" -m json.tool "$TMP_RESP" 2>/dev/null || cat "$TMP_RESP"
}

# 等待健康检查
say "0. 等待服务 ${BASE}/health"
for _ in $(seq 1 40); do
  if curl -sfS "${BASE}/health" >/dev/null 2>&1; then
    echo "服务已就绪："; curl -sS "${BASE}/health"; echo; break
  fi
  sleep 0.5
done

say "1. 健康检查与服务入口"
req GET /health
req GET /

say "2. 查看演示钻孔与岩芯箱（箱号是找实物刻度的入口）"
req GET /api/v1/holes
req GET /api/v1/boxes
req GET /api/v1/boxes/BX-02/segments

say "3. 【补取定位】查询 ZK-01 孔深 [0,1700) mm：缺芯 / 已取 / 可取"
req GET "/api/v1/holes/ZK-01/location?start_mm=0&end_mm=1700"

say "4. 登记一根新芯段，填满原缺芯 [600,750)（箱 BX-04 / SEG-ZK01-04 / 实长 150）"
req POST /api/v1/segments '{
  "hole_code": "ZK-01",
  "box_no": "BX-04",
  "segment_no": "SEG-ZK01-04",
  "length_mm": 150,
  "depth_start_mm": 600
}' "201"

say "5. 登记与已有芯段重叠的芯段 [500,600) -> 409 整笔退回"
req POST /api/v1/segments '{
  "hole_code": "ZK-01",
  "box_no": "BX-99",
  "segment_no": "SEG-DEMO-BAD",
  "length_mm": 100,
  "depth_start_mm": 500
}' "409 SEGMENT_OVERLAP"

say "6. 按定位结果补取切样：SEG-ZK01-03（BX-03）段内刻度 [100,200) -> 孔深 [1400,1500)"
req POST /api/v1/samples '{
  "segment_no": "SEG-ZK01-03",
  "scale_start_mm": 100,
  "scale_end_mm": 200,
  "sample_code": "SMP-DEMO-NEW-1",
  "operator": "演示切样员"
}' "201"

say "7. 对已取刻度 [150,250) 再登记 -> 碰到已取部分，409 整笔退回"
req POST /api/v1/samples '{
  "segment_no": "SEG-ZK01-03",
  "scale_start_mm": 150,
  "scale_end_mm": 250,
  "sample_code": "SMP-DEMO-CONFLICT"
}' "409 SAMPLE_OVERLAP"

say "8. 成批登记中一笔内部互相重叠 -> 整批退回，两条都不落库"
req POST /api/v1/samples/batch '{
  "items": [
    {"segment_no": "SEG-ZK01-03", "scale_start_mm": 0, "scale_end_mm": 100, "sample_code": "SMP-DEMO-B1"},
    {"segment_no": "SEG-ZK01-03", "scale_start_mm": 50, "scale_end_mm": 150, "sample_code": "SMP-DEMO-B2"}
  ]
}' "409 SAMPLE_OVERLAP"
req GET "/api/v1/samples?segment_no=SEG-ZK01-03"

say "9. 【核对校深】试算 SEG-ZK01-02 起点 750 -> 760（+10mm），不落库"
req POST /api/v1/holes/ZK-01/depth-corrections/preview '{
  "corrections": [{"segment_no": "SEG-ZK01-02", "depth_start_mm": 760}],
  "reason": "孔口标高复核，孔深整体 +10mm",
  "operator": "演示校深员"
}' "200 valid=true"

say "10. 核对校深期间照常登记切样：SEG-ZK01-03 刻度 [250,300) 仍可登记"
req POST /api/v1/samples '{
  "segment_no": "SEG-ZK01-03",
  "scale_start_mm": 250,
  "scale_end_mm": 300,
  "sample_code": "SMP-DEMO-DURING-CHECK",
  "operator": "演示切样员"
}' "201"

say "11. 试算非法校深：SEG-ZK01-02 -> 1200 与 SEG-ZK01-03 [1300,1700) 重叠"
req POST /api/v1/holes/ZK-01/depth-corrections/preview '{
  "corrections": [{"segment_no": "SEG-ZK01-02", "depth_start_mm": 1200}]
}' "200 valid=false"

say "12. 生效非法批次 -> 409 CORRECTION_OVERLAP，整批退回、起点不变"
req POST /api/v1/holes/ZK-01/depth-corrections '{
  "corrections": [{"segment_no": "SEG-ZK01-02", "depth_start_mm": 1200}],
  "reason": "故意制造重叠的演示批次"
}' "409 CORRECTION_OVERLAP"

say "13. 生效合法校深批次（SEG-ZK01-02 -> 760）"
req POST /api/v1/holes/ZK-01/depth-corrections '{
  "corrections": [{"segment_no": "SEG-ZK01-02", "depth_start_mm": 760}],
  "reason": "孔口标高复核，孔深整体 +10mm",
  "operator": "演示校深员"
}' "201 revision_after=1"

say "14. 校深生效后重新查询 [0,1700)：已取位置随芯段换算到新孔深"
req GET "/api/v1/holes/ZK-01/location?start_mm=0&end_mm=1700"

say "15. 校深批次审计历史 + 箱子视图（BX-02 中 SEG-ZK01-02 已是新起点 760）"
req GET /api/v1/holes/ZK-01/depth-corrections
req GET /api/v1/boxes/BX-02/segments

say "演示流程完成。浏览器打开 ${BASE}/docs 可继续交互体验。"
