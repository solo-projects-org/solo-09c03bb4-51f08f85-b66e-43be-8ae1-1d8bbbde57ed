#!/usr/bin/env bash
# 公共题 q1 核查 API 试跑集合（依赖 curl；有 jq 时自动美化输出）。
# 用法：
#   docker compose up -d --build        # 先启动服务（或本地 uvicorn）
#   bash scripts/question_check_demo.sh # 再跑本脚本
#   BASE=http://127.0.0.1:8000 bash scripts/question_check_demo.sh
#
# 场景：38 人专用样本，按「余分 r = 总分 - q1 得分」分 5 层。
# 干净库 + min_samples=3 的手算结果：
#   r=10  A(4人,均分75)   B(3人,均分200/3) 层差 25/3 权重 3
#   r=20  A(6人,均分65)   B(5人,均分60)    层差 5    权重 5
#   r=30  A(5人,均分80)   B(4人,均分70)    层差 10   权重 4
#   r=40  A 仅 2 人（<3），r=50 乙卷 0 人 -> 不达标但仍列出人数
#   总体加权分差 D = (3*25/3 + 5*5 + 4*10) / 12 = 7.5
# 随后更正 QCA05（总分 80->90，q1 仍 60），余分 20->30 跨层：
#   D' = (3*25/3 + 5*6 + 4*20/3) / 12 = 245/36 ≈ 6.8056
#
# 脚本可重复执行：开头的录入是 upsert，会把 QC 样本复位到初始设计值。
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
EXAMPLES="$HERE/../examples"
jqf() { if command -v jq >/dev/null 2>&1; then jq . 2>/dev/null || cat; else cat; fi; }
post() { curl -sS -X POST "$BASE$1" -H 'Content-Type: application/json' -d "$2"; }
get()  { curl -sS "$BASE$1"; }
seed() { # exam_id paper total q1_score
  post /records "$(printf '{"exam_id":"%s","paper":"%s","total_score":%s,"common_scores":{"q1":%s}}' "$1" "$2" "$3" "$4")" >/dev/null
}

echo "== 0. 健康检查（公共题配置应为 q1） =="
get /health | jqf

echo "== 1. 已配置题目与回填状态（未回填时 status=not_backfilled） =="
get /questions | jqf
echo "--- 未回填就查询会返回 409 question_summary_not_ready（干净库首次运行可见） ---"
pre_body="$(mktemp)"
pre_code="$(curl -sS -o "$pre_body" -w '%{http_code}' "$BASE/questions/q1/check?min_samples=3")"
echo "HTTP_STATUS:$pre_code"
jqf < "$pre_body"
rm -f "$pre_body"

echo "== 2. 录入专用核查样本：甲卷 20 人 =="
# r=10：(q70,T80)x2、(q80,T90)x2
seed QCA01 A 80 70; seed QCA02 A 80 70
seed QCA03 A 90 80; seed QCA04 A 90 80
# r=20：(q60,T80)x3、(q70,T90)x3
seed QCA05 A 80 60; seed QCA06 A 80 60; seed QCA07 A 80 60
seed QCA08 A 90 70; seed QCA09 A 90 70; seed QCA10 A 90 70
# r=30：(q80,T110)x5
for i in 11 12 13 14 15; do seed "QCA$i" A 110 80; done
# r=40：(q90,T130)x2（甲卷该层仅 2 人，低于 m=3）
seed QCA16 A 130 90; seed QCA17 A 130 90
# r=50：(q100,T150)x3（乙卷无此层）
seed QCA18 A 150 100; seed QCA19 A 150 100; seed QCA20 A 150 100
echo "甲卷 20 人已录入"

echo "== 3. 录入专用核查样本：乙卷 18 人 =="
# r=10：(q60,T70)x1、(q70,T80)x2
seed QCB01 B 70 60
seed QCB02 B 80 70; seed QCB03 B 80 70
# r=20：(q60,T80)x5
for i in 04 05 06 07 08; do seed "QCB$i" B 80 60; done
# r=30：(q70,T100)x4
for i in 09 10 11 12; do seed "QCB$i" B 100 70; done
# r=40：(q80,T120)x6
for i in 13 14 15 16 17 18; do seed "QCB$i" B 120 80; done
echo "乙卷 18 人已录入"

echo "== 4. 回填 q1 题项摘要（从 score_summary 聚合，单事务重建） =="
curl -sS -X POST "$BASE/questions/q1/backfill" | jqf

echo "== 5. 分层查询：每卷最低样本数 min_samples=3（GET） =="
echo "预期干净库：3 个达标层 r=10/20/30，weighted_mean_diff_a_minus_b=7.5"
get '/questions/q1/check?min_samples=3' | jqf

echo "== 6. 高门槛 min_samples=7：没有两卷都达标的层 -> 200 且提示样本不足 =="
get '/questions/q1/check?min_samples=7' | jqf

echo "== 7. POST JSON 别名查询（请求体见 examples/question_check_query.json） =="
curl -sS -X POST "$BASE/questions/q1/check" \
  -H 'Content-Type: application/json' \
  --data @"$EXAMPLES/question_check_query.json" | jqf

echo "== 8. 跨层更正 QCA05：总分 80 -> 90（q1=60 不变），余分 r=20 -> r=30 =="
echo "请求体见 examples/question_check_correction.json"
curl -sS -X POST "$BASE/records" \
  -H 'Content-Type: application/json' \
  --data @"$EXAMPLES/question_check_correction.json" | jqf

echo "== 9. 更正后复查 min_samples=3：摘要随更正同事务生效 =="
echo "预期干净库：r20 甲变为 5 人/均分 66，r30 甲变为 6 人/均分 230/3；"
echo "weighted_mean_diff_a_minus_b=245/36 ≈ 6.805555555555555"
get '/questions/q1/check?min_samples=3' | jqf

echo "== 10. 原换算试算照常可用（q1=70/80 组两卷均有样本） =="
post /trials/equate '{
  "paper_a_cutoff": 100,
  "reference_groups": [
    {"common_scores": {"q1": 70}, "reference_count": 1000},
    {"common_scores": {"q1": 80}, "reference_count": 2000}
  ]
}' | jqf

echo "全部请求完成。"
