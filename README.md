> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 冬季冰瀑攀冰线路精排与冰况打散及融冰时效重排 (`ice_climb_rank`)

纯 Python 3.11 标准库实现的冬季冰瀑攀冰线路精排、冰壁坡度/冰况多样性打散与午后融冰时效窗重排引擎（CLI + `ThreadingHTTPServer` JSON API）。

## 核心功能

- **攀冰向导上下文校验 (`alpinist_ctx_prep`)**：规范化攀登者 `WI2..WI7` 能力等级、纯冰/混合风格偏好及零度等温线海拔（`freezing_level_m`）校验。
- **冰厚与冰温稳健归一化 (`icethick_welford_norm`)**：单趟 Welford 在线均值与方差归约，在高基准偏移（如 `1e5`）与零方差常数特征下保持数值稳定，不出现除零或负方差。
- **批不变冰段安全精排 (`pitch_safety_ranker`)**：单条与填充批次推理结果逐项对齐，配合平移 LogSumExp/Softmax 极端分值防溢出与 `config_hash` 缓存。
- **坡度与冰况打散 (`icegrade_div_mix`)**：基于 Hamilton 最大余额法保证名额总和严格守恒，并在滑动窗口内打散连续同坡度/同冰况冰段。
- **午后融冰半开窗剔除与冰龄衰减重排 (`melt_age_rerank`)**：将多时区融冰危险窗统一为 UTC 半开区间 `[start_utc, end_utc)` 剔除高风险向阳冰瀑，并按成冰新鲜度指数衰减重排。
- **等温线抬升向阳温差折损裁决 (`sun_melt_adjudication`)**：按 `等温线海拔 − 冰段海拔` 与气温直减率计算海拔温差，仅对向阳坡向加重折损；折损由冰厚储备系数裁决——薄冰全额承载以防虚高，冰厚充足的向阳线路豁免以免被挤出，逐段输出裁决码与扣分值。
- **冰瀑封闭令台账与已发排单放行 (`icefall_closure` / `icefall_schedule`)**：追加式 SHA-256 链式封闭令（`PITCH/SECTOR/ASPECT/ALL` 作用域、`order_id` 幂等、晚到记录只增不回滚），排单入口钉住封闭快照剔除被封冰段；已出排序单可按当前封闭集重新放行并审计，晚到封闭令不能恢复封闭前旧结果。
- **并发策略快照钉扎**：每次排单在入口固定策略版本与单一 `freshness_half_life_hours`（及权重/哈希），并发发布或回滚时进行中的排单绝不混用新旧半衰期。
- **岩壁策略库与下游缓存联动 (`crag_policy_vault`)**：基于 SQLite WAL `BEGIN IMMEDIATE` 乐观版本锁发布或回滚坡度配额与融冰窗口策略，实时更新 `config_hash` 并使下游缓存失效；不可写路径时降级至内存态运行。
- **防篡改排单日志 (`icefall_rank_log`)**：SHA-256 哈希链式台账与临时文件 `fsync` + `os.replace` 原子快照导出。
- **离线评测 (`ice_ndcg_eval`)**：计算 `NDCG@k`、`MRR`、`Recall@k`，显式区分 `EMPTY_RELEVANT_SET`、`EMPTY_PREDICTIONS` 与 `ALL_NEGATIVE_BUCKET`。

## 快速运行

```bash
# 运行全部单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# CLI 演示与子命令
PYTHONPATH=src python3 -m ice_climb_rank.cli demo
PYTHONPATH=src python3 -m ice_climb_rank.cli degraded
PYTHONPATH=src python3 -m ice_climb_rank.cli rerank --climber-grade WI5 --preference PURE_ICE --freezing-level-m 3800 --climb-time-utc 2026-01-18T06:45:00Z
# 冰瀑排单入口：输出融冰时效排序单（含向阳温差折损裁决与封闭令执行）
PYTHONPATH=src python3 -m ice_climb_rank.cli schedule --freezing-level-m 4000 --climb-time-utc 2026-01-18T02:00:00Z
# 封闭令登记 / 查看（也可用 --order-json 内联）
PYTHONPATH=src python3 -m ice_climb_rank.cli closure register --order-file closures.json
PYTHONPATH=src python3 -m ice_climb_rank.cli closure list
PYTHONPATH=src python3 -m ice_climb_rank.cli policy show
PYTHONPATH=src python3 -m ice_climb_rank.cli eval

# 启动 HTTP 服务（默认 0.0.0.0:8000，容器映射 20014:8000）
PYTHONPATH=src python3 -m ice_climb_rank.server --host 0.0.0.0 --port 8000
# 新增 API：POST /api/v1/icefall/schedule（排单）、POST|GET /api/v1/icefall/closures（封闭令）、
#           POST /api/v1/icefall/schedule/release（已发单按当前封闭集重新放行）
```

## 目录结构

- `configs/`：默认岩壁策略配置与种子冰瀑线路库
- `sample_data/`：含多时区、脏数据、常数冰温与空集评测样例
- `docs/`：`DESIGN.md` 与 `SPEC.md`
- `src/ice_climb_rank/`：10 个独立业务子包与编排层（`crag_wal_store.py`、`pipeline.py`、`cli.py`、`server.py`），其中 `sun_melt_adjudication/` 负责向阳海拔温差折损裁决，`icefall_closure/` 负责封闭令链式台账，`icefall_schedule/` 负责融冰时效排序单文档与已发单放行；
- `tests/`：各子包独立单元测试与端到端集成测试
