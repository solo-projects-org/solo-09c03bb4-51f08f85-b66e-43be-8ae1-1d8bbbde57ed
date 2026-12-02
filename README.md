# 甲乙卷分数线换算 API

教研员核对甲卷（A 卷）一条分数线在乙卷（B 卷）对应多少分的换算服务。
基于两卷共有的一组公共题，将考生按「公共题得分组合」分组，以参考人群的
组占比加权两卷各自的总分分布，做等百分位（累计占比）换算。

同时提供**单道公共题核查 API**：指定题号后从已有成绩汇总回填该题摘要，
按「总分 − 本题得分」的余分分层，核对该题在甲乙卷同余分层内的均分差，
并以各层两卷较少人数为权重给出总体加权平均分差，供教研员决定该题是否继续共用。

- 技术栈：FastAPI + SQLite（WAL 模式），容器化 Docker Compose 一键启动
- 所有分数（总分、各公共题得分、分数线）均为 0～150 的整数
- 公共题编号通过环境变量 `COMMON_QUESTIONS` 配置，支持多道公共题
- 新增核查功能不引入新依赖，原有录入/更正/换算接口与演示全部保持可用

## 换算口径

设参考人群中公共题组 g 的人数为 w_g，总人数 W = Σw_g，组占比 = w_g / W。
每卷按组分别统计总分分布，加权累计分布为：

```
F_paper(x) = Σ_g (w_g / W) × (组 g 中总分 ≤ x 的人数 / 组 g 样本人数)
```

1. 计算甲卷分数线 cutoff 处的累计占比 `F_A(cutoff)`；
2. 在乙卷整数分 0～150 上，返回满足 `F_B(x) ≥ F_A(cutoff)` 的最低整数分 x。

占比比较全程使用 `Fraction` 精确分数，仅输出时转浮点，避免边界取分误差。

**缺样规则**：参考人数大于 0 的组，若在甲卷或乙卷没有任何样本，接口返回
`409`，在 `missing` 中逐项列出卷型（A/B）与公共题得分，本次不出数。
参考人数为 0 的组不参与加权、不参与缺样判断。

## 数据一致性设计

- `examinees` 存考生原记录（匿名考生号为主键），`score_summary` 存
  「卷型 × 公共题组 × 总分 → 人数」的汇总。
- 录入/更正为单条 upsert，在一个 `BEGIN IMMEDIATE` 事务内完成：
  旧汇总格 −1 → 写考生记录 → 新汇总格 +1，一起提交；任一步失败整体回滚，
  保留原数据。更正只动该考生自己的原记录和受影响的汇总格。
- 换算走独立只读连接，只读取汇总表；WAL + 写锁保证更正期间读请求照常按
  已提交数据服务，不会读到半更新状态。
- 题项核查另有 `question_check_summary`（题 × 卷 × 余分层 → 人数、
  该题得分合计）与 `question_check_state`（回填 ready 标记）：
  - **回填**在单个写事务内「从 `score_summary` 聚合 → 删旧摘要 → 重建 →
    置 ready」，失败整体回滚，上一份已开放摘要与全部已提交成绩保留，
    可直接重试；回填事务与录入事务经同一写锁串行化，回填期间录分/更正
    照常提交（等待写锁而非报错），换算只读 WAL 快照不受阻。
  - 摘要 ready 后，每次 `/records` 录入/更正都在**同一事务**内增量移动
    受影响的余分桶（旧贡献 −1、新贡献 +1），录分/更正与摘要一起生效；
    未回填的题目不维护摘要，由之后的回填从 `score_summary` 一次性重建
    （该次录入已在同一事务更新 `score_summary`，重建必含最新成绩）。
  - 核查查询只读 `question_check_summary` 与 ready 状态，不扫描原记录或
    旧汇总，因此开放查询时反映的是回填提交时刻的最新已提交成绩，其后的
    改动由上述同事务增量维护保持最新。

## 启动（Docker Compose）

```bash
docker compose up -d --build
# 健康检查
curl http://127.0.0.1:8000/health
# 交互式文档
open http://127.0.0.1:8000/docs
```

数据落在命名卷 `score_data` 内的 `/data/scores.db`。
多公共题场景修改 `docker-compose.yml` 中的 `COMMON_QUESTIONS`，例如 `"q1,q2"`。

## API

### `POST /records` — 录入或更正（按匿名考生号 upsert）

```bash
curl -X POST http://127.0.0.1:8000/records \
  -H 'Content-Type: application/json' \
  -d @examples/record.json
```

```json
{"exam_id": "A01", "paper": "A", "total_score": 90, "common_scores": {"q1": 60}}
```

- `paper` 支持 `A`/`B`，也接受中文 `甲`/`甲卷`/`乙`/`乙卷`
- 同一 `exam_id` 再次提交即更正，响应中 `corrected=true` 并返回 `previous`
- 校验失败（分数越界、卷型非法、公共题缺失/多余）返回 `422`

### `POST /trials/equate` — 换算试算（只读汇总）

```bash
curl -X POST http://127.0.0.1:8000/trials/equate \
  -H 'Content-Type: application/json' \
  -d @examples/trial.json
```

请求体含甲卷分数线与参考人群各公共题得分组的人数：

```json
{
  "paper_a_cutoff": 100,
  "reference_groups": [
    {"common_scores": {"q1": 60}, "reference_count": 1000},
    {"common_scores": {"q1": 90}, "reference_count": 2000}
  ]
}
```

成功返回乙卷对应最低整数分、甲卷目标累计占比、组权重及两卷 0～150 的
完整加权累计分布；缺样返回 `409`：

```json
{
  "error": "missing_samples",
  "message": "参考组在部分卷别缺样，本次不出数",
  "missing": [{"paper": "B", "common_scores": {"q1": 60}}]
}
```

### 其他

- `GET /records/{exam_id}`：查单个考生已生效记录
- `GET /summary`：只读查看当前汇总分布与考生总数
- `GET /health`：健康检查与当前公共题配置

## 公共题核查 API（余分层得分差异）

核对一道公共题 `qid`（必须是 `COMMON_QUESTIONS` 中已配置的题号，默认 `q1`）
在甲乙卷上的得分差异。先回填题项摘要，再按余分分层查询。

### 核查口径

对每名考生，设该题得分为 `s`、总分为 `T`，余分（扣除本题后的其余总分）：

```
r = T - s
```

在每个余分层 `r`、每卷 `p ∈ {A,B}` 内，摘要记录人数 `n_{p,r}` 与该题得分
合计 `S_{p,r}`，层内该题均分 `μ_{p,r} = S_{p,r} / n_{p,r}`。

查询时给定**每卷最低样本数** `m`（正整数）：

1. 列出所有余分层在甲、乙两卷的人数（缺卷记 0）；
2. 两卷人数都满足 `n_{A,r} ≥ m` 且 `n_{B,r} ≥ m` 的层为达标层，
   返回层分差 `d_r = μ_{A,r} − μ_{B,r}`（甲卷均分减乙卷均分）；
3. 以该层两卷中较少的人数 `w_r = min(n_{A,r}, n_{B,r})` 为权重，
   总体加权平均分差：

```
D = Σ_{达标层} w_r · d_r / Σ_{达标层} w_r
```

均分、分差与加权全程使用 `Fraction` 精确计算，仅输出时转浮点。
没有任何达标层时返回 `200` 且 `insufficient_samples=true`、
`weighted_mean_diff_a_minus_b=null`，`message` 提示样本不足，
但各层两卷人数仍完整列出；摘要未回填时查询返回 `409`
`question_summary_not_ready`。

### `GET /questions` — 已配置题目与回填状态

```bash
curl http://127.0.0.1:8000/questions
```

返回 `common_questions` 与每题的 `status`（`not_backfilled` 或 `ready`）、
回填时间、余分层数与人数。

### `POST /questions/{qid}/backfill` — 从成绩汇总回填该题摘要

```bash
curl -X POST http://127.0.0.1:8000/questions/q1/backfill
```

回填只读取既有 `score_summary`（展开公共题组键取本题得分），在一个事务内
重建 `question_check_summary` 并置 ready：

```json
{
  "question_id": "q1",
  "status": "ready",
  "backfilled_at": "2026-12-02T02:42:08.334Z",
  "source": "score_summary",
  "layers": 5,
  "summary_buckets": 9,
  "total_headcount": 38,
  "papers": {"A": {"strata": 5, "headcount": 20}, "B": {"strata": 4, "headcount": 18}}
}
```

- `layers` 为两卷并集的余分层数；`summary_buckets` 为「卷 × 余分层」摘要格数。
- 回填失败返回 `500` `error=backfill_failed`，事务回滚，**已提交成绩不受影响**，
  重复调用即可重试；对已 ready 的题再次回填失败时，上一份摘要仍可查询。
- 回填期间 `/records` 录分/更正与 `/trials/equate` 试算照常可用。

### `GET /questions/{qid}/check?min_samples=N` — 分层核查（只读该题摘要）

```bash
curl 'http://127.0.0.1:8000/questions/q1/check?min_samples=3'
```

`min_samples` 为必填正整数，`0`、负数或缺失返回 `422`。也提供等价的
POST JSON 别名（请求体见 `examples/question_check_query.json`）：

```bash
curl -X POST http://127.0.0.1:8000/questions/q1/check \
  -H 'Content-Type: application/json' \
  -d @examples/question_check_query.json
# 也接受 {"min_samples_per_paper": 3}
```

成功响应节选（38 人演示数据集，`m=3` 的干净库手算 `D=7.5`）：

```json
{
  "question_id": "q1",
  "min_samples_per_paper": 3,
  "insufficient_samples": false,
  "layer_count": 5,
  "eligible_layer_count": 3,
  "weight_total": 12,
  "weight_basis": "min(headcount_A, headcount_B)",
  "weighted_mean_diff_a_minus_b": 7.5,
  "layers": [
    {
      "remainder": 10,
      "paper_a": {"headcount": 4, "question_score_sum": 300, "question_score_mean": 75.0},
      "paper_b": {"headcount": 3, "question_score_sum": 200, "question_score_mean": 66.66666666666667},
      "min_headcount": 3,
      "eligible": true,
      "mean_diff_a_minus_b": 8.333333333333334,
      "weight": 3
    }
  ],
  "eligible_layers": [
    {"remainder": 10, "count_a": 4, "count_b": 3, "mean_a": 75.0, "mean_b": 66.66666666666667, "mean_diff_a_minus_b": 8.333333333333334, "weight": 3},
    {"remainder": 20, "count_a": 6, "count_b": 5, "mean_a": 65.0, "mean_b": 60.0, "mean_diff_a_minus_b": 5.0, "weight": 5},
    {"remainder": 30, "count_a": 5, "count_b": 4, "mean_a": 80.0, "mean_b": 70.0, "mean_diff_a_minus_b": 10.0, "weight": 4}
  ],
  "message": null
}
```

更正跨层后摘要即时变化。例如把 `QCA05` 的总分从 80 更正为 90（q1 仍 60），
其余分由 `20` 跨到 `30`（请求体见 `examples/question_check_correction.json`），
复查 `m=3` 时 `r=20` 甲卷变为 5 人/均分 66、`r=30` 甲卷变为 6 人/均分 230/3，
总体加权分差变为 `245/36 ≈ 6.8056`。

## 一键试跑

服务启动后执行（录入 44 人样本 → 试算 → 更正 → 缺样演示）：

```bash
bash scripts/demo.sh
```

公共题核查的完整试跑（38 人专用样本 → 回填 q1 摘要 → 分层查询 →
高门槛样本不足 → 更正跨余分层 → 复查加权分差 → 原换算照常）：

```bash
bash scripts/question_check_demo.sh
# 可选：BASE=http://127.0.0.1:8000
```

该脚本可重复执行（录入为 upsert，会把核查样本复位到初始设计值）。
若先跑过 `demo.sh` 再跑本脚本，两批数据会合并进同一摘要，脚本中注释的
手算值对应**干净库**（`docker compose down -v` 后重新 `up`）；
跨层更正导致的层内变化与接口行为不受影响。自动化断言见
`tests/test_question_check.py`（含回填中并发改分、失败重试与回滚）。

演示数据集的手算结果（公共题 q1，两组参考人数 1000/2000，权重 1/3、2/3）：

| 量 | 计算 | 值 |
| --- | --- | --- |
| 甲卷 F_A(100) | 1/3×4/10 + 2/3×9/12 | 19/30 ≈ 0.6333 |
| 乙卷 F_B(90) | 1/3×3/10 + 2/3×6/12 | 13/30 < 19/30 |
| 乙卷 F_B(100) | 1/3×10/10 + 2/3×6/12 | 20/30 ≥ 19/30 |

因此甲卷 100 分对应乙卷最低整数分 **100**。

## 本地开发（无 Docker 时）

```bash
# 依赖安装到项目内独立目录，不污染系统 Python
python3 -m pip install --target=.pylibs -r requirements.txt httpx pytest
PYTHONPATH=.pylibs:. \
  DATABASE_URL=./run-data/scores.db COMMON_QUESTIONS=q1 \
  python3 -m uvicorn app.main:app --port 8000

# 测试（21 个用例：换算口径、更正、缺样、事务回滚、并发读写、多公共题、
# 题项核查回填/分层加权/跨层更正/回填失败重试/回填中并发改分）
PYTHONPATH=.pylibs:. python3 -m pytest tests/
```

## 目录结构

```
app/            FastAPI 应用（config/db/models/repository/scoring/question_check/main）
tests/          pytest 端到端测试（test_api / test_multi_question / test_question_check）
scripts/demo.sh                原换算流程的可试跑 API 请求集合
scripts/question_check_demo.sh 公共题核查：回填 + 分层查询 + 更正跨层的可试跑请求集合
examples/       请求体样例（record/trial/question_check_query/question_check_correction）
Dockerfile, docker-compose.yml, requirements.txt
```
