#!/usr/bin/env bash
# 可试跑的 API 请求集合（依赖 curl 与 jq）。
# 用法：
#   docker compose up -d --build        # 先启动服务
#   bash scripts/demo.sh                # 再跑本脚本
#
# 场景：公共题 q1 两个得分组（60 分组参考 1000 人，90 分组参考 2000 人）。
# 甲卷分数线 100，预期换算到乙卷 100 分（等百分位，见 README 手算）。
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"
jqf() { if command -v jq >/dev/null; then jq .; else cat; fi; }

post() { curl -sS -X POST "$BASE$1" -H 'Content-Type: application/json' -d "$2"; }
get()  { curl -sS "$BASE$1"; }

echo "== 1. 健康检查 =="
get /health | jqf

echo "== 2. 录入甲卷（A）样本 =="
# q1=60 组：90 分 4 人，110 分 6 人
for id in A01 A02 A03 A04; do
  post /records "$(printf '{"exam_id":"%s","paper":"A","total_score":90,"common_scores":{"q1":60}}' "$id")" >/dev/null
done
for id in A05 A06 A07 A08 A09 A10; do
  post /records "$(printf '{"exam_id":"%s","paper":"A","total_score":110,"common_scores":{"q1":60}}' "$id")" >/dev/null
done
# q1=90 组：100 分 9 人，120 分 3 人
for id in A11 A12 A13 A14 A15 A16 A17 A18 A19; do
  post /records "$(printf '{"exam_id":"%s","paper":"A","total_score":100,"common_scores":{"q1":90}}' "$id")" >/dev/null
done
for id in A20 A21 A22; do
  post /records "$(printf '{"exam_id":"%s","paper":"A","total_score":120,"common_scores":{"q1":90}}' "$id")" >/dev/null
done
echo "甲卷 22 人已录入"

echo "== 3. 录入乙卷（B）样本 =="
# q1=60 组：80 分 3 人，100 分 7 人
for id in B01 B02 B03; do
  post /records "$(printf '{"exam_id":"%s","paper":"B","total_score":80,"common_scores":{"q1":60}}' "$id")" >/dev/null
done
for id in B04 B05 B06 B07 B08 B09 B10; do
  post /records "$(printf '{"exam_id":"%s","paper":"B","total_score":100,"common_scores":{"q1":60}}' "$id")" >/dev/null
done
# q1=90 组：90 分 6 人，110 分 6 人
for id in B11 B12 B13 B14 B15 B16; do
  post /records "$(printf '{"exam_id":"%s","paper":"B","total_score":90,"common_scores":{"q1":90}}' "$id")" >/dev/null
done
for id in B17 B18 B19 B20 B21 B22; do
  post /records "$(printf '{"exam_id":"%s","paper":"B","total_score":110,"common_scores":{"q1":90}}' "$id")" >/dev/null
done
echo "乙卷 22 人已录入"

echo "== 4. 查看汇总（只读） =="
get /summary | jqf

echo "== 5. 试算：甲卷分数线 100 -> 乙卷对应分 =="
post /trials/equate '{
  "paper_a_cutoff": 100,
  "reference_groups": [
    {"common_scores": {"q1": 60}, "reference_count": 1000},
    {"common_scores": {"q1": 90}, "reference_count": 2000}
  ]
}' | jqf

echo "== 6. 更正考生 A01：甲卷 90 -> 105（跨过分数线，汇总随之移动，再试算） =="
post /records '{"exam_id":"A01","paper":"A","total_score":105,"common_scores":{"q1":60}}' | jqf
post /trials/equate '{
  "paper_a_cutoff": 100,
  "reference_groups": [
    {"common_scores": {"q1": 60}, "reference_count": 1000},
    {"common_scores": {"q1": 90}, "reference_count": 2000}
  ]
}' | jqf

echo "== 7. 缺样演示：参考组 q1=75 在两卷均无样本，应返回 409 且不出数 =="
post /trials/equate '{
  "paper_a_cutoff": 100,
  "reference_groups": [
    {"common_scores": {"q1": 60}, "reference_count": 1000},
    {"common_scores": {"q1": 75}, "reference_count": 500}
  ]
}' | jqf
