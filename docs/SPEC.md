# 系统契约与架构规范（SPEC）

## 1. 业务目标与主链路

本系统处理「观众博物馆临展候选列表 + 展厅实时客流 + 闭展倒计时」输入，输出兼顾预约转化率、消防限流合规、题材滑动窗打散、临闭展/新展冷启保量与**整单时间预算可走完**的终排清单。

```
Visitor + Candidates (JSON)
   │
   ▼
[M1] gallery_feature_pack      ── 掩码对齐历史序列、脏值清洗、空候选安全封装
   │ (PackedExhibitVector[])
   ▼
[M2] booking_ctr_scorer        ── 数值稳定 Sigmoid/Softmax、温度缩放校准与拒识
   │ (CtrBatchScoreReport)
   ├──────────────────────────────────────────┐
   ▼                                          │
[M3] crowd_cap_arbiter  ◄── [M6] curator_quota_book (SQLite WAL 乐观锁版本 + Hamilton 配额)
   │ (CrowdArbitrationSummary)                │
   ▼                                          │
[M4] theme_window_mixer ◄─────────────────────┘
   │ (ThemeMixReport: 异构渠道校准 + 题材滑动窗打散 + 配额桶约束)
   ▼
[M5] closing_decay_boost       ── 闭展倒计时半衰期加权 + 新展冷启保量 + 维持滑动窗约束
   │ (ClosingScheduleResult)
   ▼
[M8] visit_time_budget         ── 整单累计观展+跨厅步行耗时核算；剩余时间预算约束下
   │                             价值最大化选组合并按滑动窗重排，版本同版收缩
   │ (TimeBudgetPlan + 收缩后的 ClosingScheduleResult)
   ▼
[M7] visit_rank_recorder       ── 7 项不变量对账（含 visit_time_budget_route）+ SQLite WAL 台账落盘 + 原子 JSON 导出
```

## 2. 模块依赖 DAG 约束

- `core/gallery_wal_db.py`：独立基础设施层（WAL 连接管理、建表、`write_json_atomic`），不依赖 M1..M8。
- 业务模块依赖边严格无环：`M2 -> M1`、`M3 -> {M2, M6}`、`M4 -> {M3, M6}`、`M5 -> M4`、`M8 -> {M5, M6, M1}`、`M7 -> {M5, M6}`（M7 仅接收 M8 产出的普通 dict 审计快照，不导入 M8 实现）。
- 跨模块导入仅允许引用公开门面（`__init__.py`、`contracts.py`、`service.py`），禁止直接穿透同级模块的内部引擎实现文件。

## 3. 核心数据结构与字段字典

### 3.1 观众上下文（`VisitorContext`）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `visitor_id` | `str` | 观众唯一标识 |
| `preferred_themes` | `tuple[str, ...]` | 显式偏好题材（`calligraphy`/`bronze`/`ceramic`/`digital_art`） |
| `recent_theme_history` | `tuple[str, ...]` | 历史观展题材变长序列 |
| `recent_dwell_minutes` | `tuple[float, ...]` | 对应历史观展停留时长（分钟） |
| `max_walk_minutes` | `float` | 观众可接受步行耗时上限（分钟），供 M3 `P6_WALK_DISTANCE_PENALTY` 对单展 `walk_minutes_from_gate` 做软惩罚 |
| `is_member` | `bool` | 是否为博物馆会员（影响预约制特展匹配度） |
| `party_size` | `int` | 同行人数（参与展厅剩余承载安全缓冲校验） |
| `remaining_minutes` | `float \| None` | 观众本场剩余可停留时间预算（分钟）；缺省时 M8 按 `(closing_hour - visit_hour)*60` 推导 |
| `closing_hour` | `float \| None` | 观众知晓的闭馆时刻（24h 小数，如 `17.5` 表示 17:30）；缺省取策略 `time_budget.default_closing_hour` |

### 3.2 临展候选（`ExhibitCandidate`）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `exhibit_id` | `str` | 临展唯一编号（空值将被 M1 拦截并记入 `dropped_invalid_ids`） |
| `theme` | `str` | 题材类别（自动归并同义别名如 `porcelain -> ceramic`） |
| `hall_id` | `str` | 所在展厅编号，用于匹配 M6 实时限流配置 |
| `recall_channel` | `str` | 召回渠道（`editorial`/`collaborative`/`spatial_nearby`/`closing_alert`） |
| `channel_raw_score` | `float \| None` | 渠道原始异构分（各渠道量纲不同，由 M4 统一校准至 `[0, 1]`） |
| `historical_ctr` / `booking_rate` | `float \| None` | 历史点击率与预约转化率 |
| `days_to_close` | `float` | 距离闭展剩余天数（`<= 0` 由 M3 硬拦截） |
| `days_since_open` / `daily_impressions` | `float` / `int` | 开馆天数与日均曝光量（驱动 M5 新展冷启保量曲线） |
| `hall_live_visitors` / `hall_capacity` | `int` | 实时在厅人数与物理容量 |
| `is_emergency_closed` | `bool` | 紧急闭厅检修标记（最高优先级 `P0` 拦截） |
| `curator_priority_tier` | `int` | 策展置顶等级（`>= 2` 触发 `P4` 提权，但不可覆盖 `P0/P1/P2/P3` 安全拦截） |

### 3.3 SQLite WAL 持久化表结构

- `quota_policies`：保存当前生效策略（`policy_id`、`version`、`total_slots`、`window_size`、`max_per_theme_in_window`、`hall_caps_json`、`theme_weights_json`），通过 `WHERE policy_id=? AND version=?` 原子 CAS 更新防止并发覆盖。
- `quota_revisions`：记录每次策略版本升级的 `from_version -> to_version` 快照与操作人审计。
- `rank_ledgers`：持久化终排批次结果、策略版本号、对账检查明细与原子导出路径。

## 4. 对账不变量清单（M7）

1. `policy_version_lineage`：终排清单全部展项、调度结果与配额分配的版本号与 M6 当前版本严格一致。
2. `unique_exhibits`：终排清单中无重复 `exhibit_id`。
3. `quota_conservation_sum`：Hamilton 分摊后的整数坑位总和严格等于 `policy.total_slots`（`conservation_delta == 0`）。
4. `slot_capacity_bound`：输出展项数不超过 `policy.total_slots`。
5. `finite_scores_and_positions`：全部最终得分有限（无 `NaN`/`Inf`）且排位严格连续 `1..N`。
6. `sliding_window_theme_diversity`：在候选包含多种题材时，任意长度为 `window_size` 的连续窗口内同一题材不超过 `max_per_theme_in_window`。
7. `visit_time_budget_route`（M8 接入时）：落账终排与 `TimeBudgetPlan.selected_ids` 顺序完全一致；`total_time_minutes <= budget_minutes`（含浮点容差）；计划与全部展项的 `policy_version` 等于 M6 当前版本；`window_preserved=true`。该检查随 `time_budget` 审计快照一并写入 `rank_ledgers.quota_report_json`。

## 5. M8 整单时间预算与终排收缩契约（`visit_time_budget`）

### 5.1 预算解析（`resolve_budget`）

优先级：请求体顶层 `time_budget` 对象 / 顶层预算标量别名 > `visitor.remaining_minutes`（含 `time_budget_minutes`、`budget_minutes` 等别名）> 时钟推导 `max(0, (closing_hour - visit_hour) * 60)`。`closing_hour` 依次取请求覆盖、`visitor.closing_hour`、策略配置 `time_budget.default_closing_hour`。最后扣除 `safety_buffer_minutes` 得到硬预算 `budget_minutes`。观众临近闭馆（`visit_hour` 接近 `closing_hour`）时预算自动收窄，终排随之收缩；已过闭馆时刻预算为 0，输出安全空组合且对账仍通过。

### 5.2 整单耗时模型（`account_route`）

对按终排顺序排列的组合逐项累加：

- 观展耗时：`Σ sanitized_avg_dwell_minutes`（缺失/非正/非有限回退 `default_dwell_minutes=30`，并裁剪到 `[1, max_dwell_minutes=180]`）。
- 步行耗时：
  - 入口段：首展 `walk_minutes_from_gate`（`include_gate_access`，默认开）；
  - 跨厅段：相邻展项展厅转移耗时，优先查 `time_budget.hall_walk_matrix`（支持展厅 id 与区域键、双向对称），否则按 `hall_<zone>_<nn>` 解析区域：同厅 `same_hall_transfer_minutes=2`、同区（如 `hall_east_01`↔`hall_east_02`）`same_zone_transfer_minutes=4`、跨区 `cross_zone_transfer_minutes=9`；脏值回退 `default_gate_walk_minutes=12`；
  - 出口段：末展 `walk_minutes_from_gate`（`include_exit_walk`，默认开）。
- `total_minutes = viewing + walking`，并输出每段 `RouteLegAccounting` 与分类计数。

### 5.3 约束选择与防朴素压缩

- 候选池为 M5 终排 `ClosingScheduleResult.ranked_items`（收缩只删减/重排，不从 overflow 拉新），数量受 `policy.total_slots` 上界约束。
- 每个候选子集先经与 M5 同语义的评分降序滑动窗贪心排序，并要求 `count_window_violations == 0`（同题材过度集中、无法打散的子集直接不可行），再计算该交付顺序的整单耗时，要求 `total <= budget + tolerance`。
- 在所有可行子集中最大化 `Σ final_schedule_score`（即保留现排序入口的排序价值；M5 分数已融合预约 CTR、校准渠道分、闭展加权与冷启保量），tie-break 为 `(总分, 展项数, 原排位之和, 展项 id 元组)`，全程确定性。池大小 ≤ `max_exhaustive_pool=20` 时穷举 `2^n` 子集取最优；更大池回退确定性评分贪心 + 增量改进。
- 该目标避免「只压总耗时 / 优先删最长展项」的朴素反模式：高点击长耗时重磅特展只要在预算内与任一可行伴组共存即被保留；预算不足以容纳时才按全局价值最优收缩。预算低于任一单展最短路线时输出空组合，`shrink_reason=budget_below_shortest_route`。
- 产出为重新连续编号 `1..N`、`policy_version` 透传的新 `ClosingScheduleResult` 与含逐段耗时、`selected_ids/dropped_ids/drop_reasons`、预算来源的 `TimeBudgetPlan`；由 `MuseumRankPipeline.run_rerank`（CLI `demo`/`degraded`/`rerank` 与 HTTP `/api/rerank` 共用的现排序入口）在 M7 之前交付，M7 将计划快照与第 7 项不变量同版落账。
