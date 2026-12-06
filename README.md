> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 博物馆临展推荐精排与题材打散展期时效重排（`exhibit_feed_rank`）

面向大型博物馆临展推荐场景的纯 Python 3.11 标准库后端排序服务与命令行引擎。输入观众上下文、临展多路候选集及展厅实时客流状态，输出兼顾预约转化、展厅限流安全裁决、书画/青铜/陶瓷/数字艺术题材滑动窗打散、临闭展/新展冷启时效加权与**整单累计观展+跨厅步行时间预算终排收缩**的终排单，并在 SQLite WAL 中落盘可对账台账。

## 核心特性

- **零第三方依赖**：仅依赖 Python 3.11 标准库（`sqlite3`、`http.server`、`argparse`、`math`、`json`、`unittest`），无需 `pip`/`uv` 联网装包，原生兼容 Apple Silicon (`arm64`) 与 `x86_64`。
- **8 个物理独立领域子包**：严格遵循无环依赖图（DAG），跨模块仅通过公开 `contracts.py` / `service.py` / `__init__.py` 门面衔接。
- **整单时间预算终排收缩（M8 `visit_time_budget`）**：不再只逐项软惩罚单展 `walk_minutes_from_gate`，而是对终排组合核算 `Σ avg_dwell_minutes +  gate→首厅 + 相邻厅跨厅步行 + 末厅→出口` 全链路耗时，硬性落入观众剩余时间预算（显式 `remaining_minutes`，或由 `visit_hour` 与闭馆时刻 `closing_hour` 推导，临近闭馆自动收窄）。收缩采用带滑动窗约束的价值最大化选组合（子集枚举 + 确定性 tie-break，大候选回退贪心搜索），而非朴素压缩时长，高点击长耗时重磅特展在预算可覆盖时保留前排；展厅配额新版本收紧与观众临近闭馆两条路径都按新预算收缩，收缩后的终排与 M6 新版本同版写入 M7 对账台账（新增 `visit_time_budget_route` 不变量）。
- **跨模块策略版本传播**：`curator_quota_book`（M6）在 SQLite WAL 中维护乐观锁配额版本，修改展厅客流上限与题材权重后，新版本号自动传播至 `crowd_cap_arbiter`（M3）、`theme_window_mixer`（M4）、`closing_decay_boost`（M5）、`visit_time_budget`（M8）与 `visit_rank_recorder`（M7）对账台账。
- **全链路防御性语义**：覆盖单条与混长拼批特征掩码一致性、空候选与脏指标安全降级、数值稳定 Softmax/Sigmoid、温度缩放校准拒识、多规则优先级冲突硬裁决、多路异构分数校准与最大余额法（Hamilton）整数坑位守恒分摊。

## 快速运行

```bash
# 1. 运行全量单元测试（纯标准库 unittest）
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 2. 运行正常样本全链路演示（输出标准 JSON）
PYTHONPATH=src python3 -m exhibit_feed_rank.cli demo

# 3. 运行脏数据与降级样本演示（验证拒识、硬裁决与空缺安全语义）
PYTHONPATH=src python3 -m exhibit_feed_rank.cli degraded

# 4. 持久化 WAL 策展配额版本更新（带乐观锁 expected-version 校验）
PYTHONPATH=src python3 -m exhibit_feed_rank.cli --db /tmp/museum_rank.db \
  update-quota --expected-version 1 --hall-cap hall_east_01=130 --reason "节假日东厅限流"

# 5. 启动 HTTP 服务（默认端口 8000；Compose 映射宿主 18310:8000）
PYTHONPATH=src python3 -m exhibit_feed_rank.server --host 127.0.0.1 --port 8000
```

## 整单时间预算终排收缩（M8）

`/api/rerank` 与 `cli rerank/demo/degraded` 在 M5 之后、M7 落账之前统一执行 M8：对终排组合核算
`Σ avg_dwell_minutes + 入口步行 + 相邻展厅跨厅步行（同厅/同区/跨区或 `hall_walk_matrix`）+ 出口步行`，
并在观众剩余时间预算内做保留排序价值最大化的滑动窗约束选组合。预算来源（优先级从高到低）：

1. 请求体顶层 `"time_budget": {"remaining_minutes": 90, "closing_hour": 18.5, ...}` 覆盖段；
2. `visitor.remaining_minutes`（别名 `time_budget_minutes` / `budget_minutes` 等）；
3. 时钟推导 `(visitor.closing_hour 或配置 time_budget.default_closing_hour - visitor.visit_hour) * 60`，
   观众临近闭馆时预算自动收窄。

响应新增 `time_budget` 段（`budget_minutes`、`total_time_minutes`、`selected_ids`、`dropped_ids`、
`drop_reasons`、`accounting.legs`、`shrink_reason`、`window_preserved`），`schedule` 即收缩重排后的终排，
`schedule_before_time_budget` 保留 M5 原单；M7 台账新增 `visit_time_budget_route` 对账项并把该快照随
M6 当前 `policy_version` 同版写入 `rank_ledgers.quota_report_json`。全部时间模型参数（闭馆时刻、各档步行
分钟、是否计入口/出口、缓冲、穷举上限、展厅矩阵）见 `configs/museum_rerank_policy.json` 的 `time_budget` 段。

```bash
# 自定义紧预算样本：观众只剩 75 分钟，终排会收缩到可走完且仍尽量保留高价值重磅特展
PYTHONPATH=src python3 -m exhibit_feed_rank.cli rerank --input my_tight_visit.json
```

```json
{
  "visitor": {"visitor_id": "vis_tight", "visit_hour": 17, "remaining_minutes": 75, "party_size": 1},
  "candidates": [ { "exhibit_id": "...", "theme": "bronze", "hall_id": "hall_west_01",
                    "avg_dwell_minutes": 45, "walk_minutes_from_gate": 9, "...": "..." } ]
}
```

## HTTP API 路由

| 方法 | 路径 | 归属模块 | 说明 |
| --- | --- | --- | --- |
| `GET` | `/healthz` | Core | 健康检查、SQLite WAL 状态与当前生效配额版本号 |
| `GET` | `/routes` | Core | 机器可读路由清单 |
| `GET` | `/api/quota` | M6 | 查询当前策展配额策略与 Hamilton 整数坑位分摊 |
| `GET` | `/api/quota/revisions` | M6 | 查询策略版本历史审计记录 |
| `POST` | `/api/quota/update` | M6 | 乐观锁 CAS 更新展厅限流与题材权重（陈旧版本返回 HTTP 409） |
| `POST` | `/api/features/pack` | M1 | 观众/临展特征打包与质量标记 |
| `POST` | `/api/ctr/score` | M2 | 预约点击率精排打分、温度缩放与低置信拒识 |
| `POST` | `/api/crowd/arbitrate` | M3 | 展厅实时客流硬裁决与多规则优先级冲突仲裁 |
| `POST` | `/api/rerank` | M1-M8 | 执行完整精排+打散+展期重排+整单时间预算收缩并落盘 WAL 对账台账（`visitor.remaining_minutes` / `visitor.closing_hour` 或顶层 `time_budget` 可覆盖预算） |
| `GET` | `/api/ledgers` | M7 | 查询近期终排对账台账列表 |
| `GET` | `/api/ledgers/<batch_id>` | M7 | 按批次号检索单条终排台账 |

## 容器部署

```bash
docker compose up --build
curl -s http://127.0.0.1:18310/healthz
```

## 文档索引

- 架构、契约与数据字典：[docs/SPEC.md](docs/SPEC.md)
- `docs/ARCHITECTURE.md`：子系统边界、关键工程约束与回归测试索引。
