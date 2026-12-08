# 冬季冰瀑攀冰线路精排与冰况打散及融冰时效重排系统设计

## 1. 项目定位与核心目标
- 应用领域：AI/ML - 搜索与推荐（精排重排与多样性-时效约束）
- 工程定位：纯 Python 3.11 标准库实现的冬季冰瀑攀冰线路候选队列精排、坡度/冰况均衡打散及午后融冰时效窗重排引擎，配合 SQLite WAL 乐观锁策略仓与 SHA-256 链式排单日志。
- 目标场景：攀冰向导在出发前依据队员 `WI2..WI7` 能力等级、纯冰/混合路线偏好及当日零度等温线海拔筛选冰瀑线路，系统先做安全精排与批不变校准，再按坡度与冰况配额滑动打散，并在出发时刻剔除午后向阳融冰危险窗后给出终排单与成冰时效排序。

## 2. 系统模块划分与调用入口

| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `alpinist_ctx_prep` | 攀登者 WI 等级、冰况偏好与冻结海拔校验 | `AlpinistCtxPrepService.prepare_context` | `src/ice_climb_rank/alpinist_ctx_prep/service.py` `src/ice_climb_rank/alpinist_ctx_prep/contracts.py` | `tests/test_alpinist_ctx_prep.py` |
| `icethick_welford_norm` | 冰厚与冰温单趟 Welford 在线归一化 | `IceThickWelfordNormService.fit_transform` | `src/ice_climb_rank/icethick_welford_norm/service.py` `src/ice_climb_rank/icethick_welford_norm/contracts.py` | `tests/test_icethick_welford_norm.py` |
| `pitch_safety_ranker` | 批不变安全精排与平移 Softmax 校准 | `PitchSafetyRankerService.rank_batch` | `src/ice_climb_rank/pitch_safety_ranker/service.py` `src/ice_climb_rank/pitch_safety_ranker/contracts.py` | `tests/test_pitch_safety_ranker.py` |
| `icegrade_div_mix` | 坡度/冰况最大余额配额与滑动窗口打散 | `IceGradeDivMixService.diversify` | `src/ice_climb_rank/icegrade_div_mix/service.py` `src/ice_climb_rank/icegrade_div_mix/contracts.py` | `tests/test_icegrade_div_mix.py` |
| `melt_age_rerank` | 午后融冰半开窗剔除与成冰新鲜度衰减重排 | `MeltAgeRerankService.rerank` | `src/ice_climb_rank/melt_age_rerank/service.py` `src/ice_climb_rank/melt_age_rerank/contracts.py` | `tests/test_melt_age_rerank.py` |
| `crag_policy_vault` | SQLite WAL 策略发布/回滚与下游缓存失效 | `POST /api/v1/crag/policy/publish` / `CLI policy` | `src/ice_climb_rank/crag_policy_vault/service.py` `src/ice_climb_rank/crag_policy_vault/contracts.py` | `tests/test_crag_policy_vault.py` |
| `icefall_rank_log` | SHA-256 链式排单台账与原子快照导出 | `GET /api/v1/journal/verify` | `src/ice_climb_rank/icefall_rank_log/service.py` `src/ice_climb_rank/icefall_rank_log/contracts.py` | `tests/test_icefall_rank_log.py` |
| `sun_melt_adjudication` | 等温线抬升时向阳冰段按海拔温差加重折损，按冰厚储备裁决承担比例 | `SunMeltAdjudicator.adjudicate` | `src/ice_climb_rank/sun_melt_adjudication/service.py` `src/ice_climb_rank/sun_melt_adjudication/contracts.py` | `tests/test_sun_melt_adjudication.py` |
| `icefall_closure` | 冰瀑封闭令追加式哈希链台账、作用域匹配与单调封闭快照 | `IcefallClosureRegistry.register_order` / `enforce` | `src/ice_climb_rank/icefall_closure/service.py` `src/ice_climb_rank/icefall_closure/contracts.py` | `tests/test_icefall_closure.py` |
| `icefall_schedule` | 融冰时效排序单文档装配与已发单按当前封闭集重新放行 | `build_melt_schedule_order` / `apply_closure_enforcement` | `src/ice_climb_rank/icefall_schedule/service.py` `src/ice_climb_rank/icefall_schedule/contracts.py` | `tests/test_schedule_entry_concurrency.py` |
| `ice_ndcg_eval` | 空集安全离线 NDCG@k / MRR / Recall@k 评测 | `POST /api/v1/eval/ndcg` / `CLI eval` | `src/ice_climb_rank/ice_ndcg_eval/service.py` `src/ice_climb_rank/ice_ndcg_eval/contracts.py` | `tests/test_ice_ndcg_eval.py` |

## 3. 关键边界条件与防错设计

| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 高海拔传感器基准偏移（`1e5`）与常数冰温序列 | 朴素二阶矩方差出现负值 `NaN` 或零方差除零崩溃 | Welford 单趟中心化递推，`eps` 置于开方内并标记零方差常数特征 | `src/ice_climb_rank/icethick_welford_norm/service.py` | `tests/test_icethick_welford_norm.py` |
| 极端安全分值（`±500`）与不等长队列动态填充 | 直接指数计算溢出，或填充位拉偏批内归一化与概率 | 最大值平移 LogSumExp/Softmax 对照 50 位 `Decimal`；冻结统计量并按有效掩码逐样本独立打分 | `src/ice_climb_rank/pitch_safety_ranker/service.py` | `tests/test_pitch_safety_ranker.py` |
| 多坡度桶按比例截断取整 | 各自四舍五入造成推荐总数多于或少于目标 `top_k` | Hamilton 最大余额法分配整数配额，缺额时按可供给桶回补，保证严格守恒 | `src/ice_climb_rank/icegrade_div_mix/service.py` | `tests/test_icegrade_div_mix.py` |
| 午后融冰窗口时区混用与端点边界 | 闭区间双计端点或本地时区与 UTC 偏差导致危险时段漏剔 | 全部窗口归一化 UTC 并严格使用半开区间 `[start_utc, end_utc)` 判定 | `src/ice_climb_rank/melt_age_rerank/service.py` | `tests/test_melt_age_rerank.py` |
| 策略并发发布与配置变更后陈旧缓存复用 | 旧版本覆盖新策略，或下游精排/重排/日志仍命中过期配置 | SQLite WAL `BEGIN IMMEDIATE` 校验 `expected_version`，变更后更新 `config_hash` 并广播失效下游缓存 | `src/ice_climb_rank/crag_policy_vault/service.py` | `tests/test_crag_policy_vault.py` |
| 离线评测全负分桶、无相关线或空预测输出 | 计算 `NDCG@k` 或 `MRR` 除零报错或虚高平均分 | 显式分离 `EMPTY_RELEVANT_SET`、`EMPTY_PREDICTIONS`、`ALL_NEGATIVE_BUCKET` 计数 | `src/ice_climb_rank/ice_ndcg_eval/service.py` | `tests/test_ice_ndcg_eval.py` |
| 不可写数据库路径或阻塞文件占坑 | 启动或落盘直接抛出 `OperationalError` 中断服务 | 捕获路径阻塞并自动切换内存降级模式，返回 `degraded=True` 与诊断原因码 | `src/ice_climb_rank/crag_wal_store.py` | `tests/test_crag_policy_vault.py` |
| 等温线抬升后向阳薄冰新鲜度分虚高、统一加重折损又挤出厚冰向阳线 | 薄冰排名虚高或冰厚充足线路被误杀 | 按海拔温差×直减率计算热负荷，再以冰厚储备系数逐段裁决承载比例，输出裁决码与台账 | `src/ice_climb_rank/sun_melt_adjudication/service.py` | `tests/test_sun_melt_adjudication.py` |
| 封闭令晚到/并发到达、已发排序单仍放行被封冰段、晚到记录回滚旧结果 | 封闭段泄漏到终排或历史结果被错误恢复 | 追加式哈希链封闭台账 + 开单封闭快照 + 已发单按当前封闭集重新放行；记录只增不删、历史日志不可变 | `src/ice_climb_rank/icefall_closure/service.py` `src/ice_climb_rank/icefall_schedule/service.py` | `tests/test_icefall_closure.py` |
| 并发发布/回滚切换半衰期时进行中排单混用新旧参数 | 同一排序单内衰减系数与配置哈希跨版本 | 开单即钉住策略快照，显式 `policy/config_hash/weights` 贯穿精排与重排 | `src/ice_climb_rank/pipeline.py` `src/ice_climb_rank/melt_age_rerank/service.py` | `tests/test_schedule_entry_concurrency.py` |

## 4. 核心一致性与工程不变式
- **批不变性与数值精度**：同一候选冰段在 `batch=1` 与填充至 `batch=8` 时，安全分数与校准概率偏差 `< 1e-6`；`±500` Logits 下对数配分函数与 50 位 `Decimal` 参考误差 `< 1e-6`。
- **配额守恒与哈希链完整性**：打散阶段输出配额总和恒等于 `min(top_k, eligible_count)`；排单日志满足 `prev_hash[i] == entry_hash[i-1]`；封闭令链同理；策略版本号 `version` 严格单调递增，封闭水位 `closure_version` 只增不减。
- **排单单点快照（半衰期不混用）**：一次 `rank_pitches`/`issue_melt_schedule` 在入口钉住 `PolicyVersionSnapshot`（含 `freshness_half_life_hours`、权重、`config_hash`）与 `ClosureSnapshot`，下游重排/精排以显式参数使用该钉扎；并发发布或回滚替换共享服务策略时，进行中的排单所有线路衰减系数、得分、日志哈希与版本均属于同一策略版本。
- **封闭令单调放行**：封闭令仅追加、按 `order_id` 幂等；到达后新开排单与已发单重新放行都必须剔除命中冰段；晚到记录（旧 `issued_at_utc`）只扩大封闭集，不修改历史排单日志、不恢复封闭前结果。
- **有向无环依赖**：10 个子包仅通过 `contracts.py` 与 `service.py` 衔接，无反向或环形依赖（`melt_age_rerank` 依赖 `sun_melt_adjudication` 契约，`crag_policy_vault` 装配二者，`pipeline`/`server`/`cli` 为编排层）。

## 5. 当前范围与运行边界
- 本项目仅使用 Python 3.11 标准库运行，不依赖第三方科学计算包或外部网络接口。
- 单机 SQLite WAL 模式服务单节点进程，不包含跨机房分布式共识协调。
