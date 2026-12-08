# `ice_climb_rank` 技术契约与算法规格 (`SPEC`)

## 1. 输入数据结构与业务域契约

### 1.1 攀登者上下文 (`ClimberContext`)
- `guide_id`: 非空字符串（向导/领队编号）。
- `max_wi_grade`: 规范化等级 `WI2..WI7`（对应整数 `2..7`），兼容全角数字、大小写及 `+` 后缀归一化。
- `style_preference`: 枚举 `PURE_ICE` | `MIXED_ROCK_ICE` | `ALPINE_ANY`。
- `freezing_level_m`: 零度等温线海拔（米），合法范围 `(0.0, 8849.0]`，拒绝 `NaN`/`Inf`/非正数。
- `climb_time_utc`: ISO-8601 时间戳（支持 `Z`、`+08:00` 等偏置），统一转为 UTC `datetime`。
- `top_k`: 期望返回终排数量，`>= 1`。

### 1.2 候选冰瀑分段 (`IcePitchCandidate`)
- `pitch_id`: 唯一线路段标识。
- `crag_sector`: 所属沟谷/冰壁分区。
- `wi_grade`: `WI2..WI7`。
- `ice_style`: `PURE_ICE` | `MIXED_ROCK_ICE`。
- `slope_bucket`: `GENTLE_45_60` | `STEEP_60_75` | `VERTICAL_75_85` | `OVERHANG_MIXED_85P`。
- `ice_condition`: `SOLID_BLUE` | `BRITTLE_COLD` | `CANDLE_SHELL` | `MIXED_DRY`。
- `ice_thickness_cm`: 冰层厚度（cm）。
- `ice_surface_temp_c`: 冰面温度（°C）。
- `slope_angle_deg`: 实测坡度（度）。
- `elevation_m`: 冰壁海拔（米）。
- `candlestick_ratio`: 冰柱空心化比例 `[0.0, 1.0]`。
- `delamination_risk`: 冰岩剥离风险 `[0.0, 1.0]`。
- `ice_age_hours`: 最近一次稳定冻结距今小时数 `>= 0.0`。
- `aspect`: 坡向代码（`N`/`NE`/`E`/`SE`/`S`/`SW`/`W`/`NW`，兼容中文与全称归一）；向阳集合默认 `S`/`SW`/`SE`。
- `solar_melt_windows`: 融冰危险时间窗列表 `[{"start": ISO8601, "end": ISO8601, "severity": str}]`。

## 2. 核心数学公式与数值容限

### 2.1 Welford 在线标准化 (`icethick_welford_norm`)
对每个数值特征列按序递推：
$$\mu_n = \mu_{n-1} + \frac{x_n - \mu_{n-1}}{n}, \quad M_{2,n} = M_{2,n-1} + (x_n - \mu_{n-1})(x_n - \mu_n)$$
样本方差 $\sigma^2 = \frac{M_{2,N}}{N}$（当 $N \ge 1$），标准化输出：
$$z_n = \begin{cases} 0.0, & \sigma^2 \le \epsilon_{\text{const}} \\ \frac{x_n - \mu_N}{\sqrt{\sigma^2 + \epsilon}}, & \text{otherwise} \end{cases}$$
其中 $\epsilon = 10^{-8}$。在均值偏移 $10^5$ 且微扰为 $10^{-3}$ 量级时，与 50 位 `Decimal` 计算方差相对误差 $< 10^{-8}$。

### 2.2 批不变平移 Softmax 与 LogSumExp (`pitch_safety_ranker`)
对任意单条请求的候选安全得分向量 $s \in \mathbb{R}^M$ 与布尔有效掩码 $m \in \{0, 1\}^M$：
- 掩码位 $m_i = 0$ 在归约前强制置为 $-\infty$。
- 若存在至少一个 $m_i = 1$，记 $s_{\max} = \max_{m_i=1} s_i$：
$$\text{LogSumExp}(s, m) = s_{\max} + \ln \sum_{m_i=1} \exp(s_i - s_{\max})$$
$$p_i = \begin{cases} \exp(s_i - \text{LogSumExp}(s, m)), & m_i = 1 \\ 0.0, & m_i = 0 \end{cases}$$
- 若整行全掩码（$\sum m_i = 0$），则所有 $p_i = 0.0$，返回 `ALL_MASKED_QUEUE`，不产生 `NaN`。
- `±500` 极端 Logits 下与 50 位 `Decimal` 参考实现绝对误差 `< 1e-6`；`batch=1` 与填充 `batch=8` 同下标误差 `< 1e-6`。

### 2.3 Hamilton 最大余额配额分配 (`icegrade_div_mix`)
给定有效候选总数 $N_{\text{avail}}$、目标长度 $K = \min(\text{top\_k}, N_{\text{avail}})$ 与桶权重 $w_b$：
1. 计算理论配额 $q_b = K \cdot \frac{w_b}{\sum_j w_j}$，先取下界 $a_b = \lfloor q_b \rfloor$。
2. 剩余名额 $R = K - \sum_b a_b$ 按小数余数 $q_b - a_b$ 降序（同余数按桶名字母序）逐一加 1。
3. 若桶 $b$ 实际可用候选数 $c_b < a_b$，将超额 $a_b - c_b$ 按可用余量与权重确定性回补至其他桶，确保 $\sum_b a_b = K$ 严格守恒。

### 2.4 融冰半开区间与新鲜度衰减 (`melt_age_rerank`)
- 危险窗判定：`start_utc <= climb_time_utc < end_utc`（半开区间 `[start_utc, end_utc)`）。
- 成冰新鲜度衰减系数：
$$f(\text{age}) = 2^{-\text{age\_hours} / H_{1/2}}$$
其中 $H_{1/2}$ 由策略配置 `freshness_half_life_hours` 指定（默认 `36.0` 小时）。重排得分：
$$S_{\text{final}} = w_{\text{safety}} \cdot p_{\text{safety}} + w_{\text{fresh}} \cdot f(\text{age}) - w_{\text{delam}} \cdot \text{delamination\_risk}$$

### 2.5 离线评测与退化状态码 (`ice_ndcg_eval`)
- `OK`：正常计算 `NDCG@k`、`MRR`、`Recall@k`。
- `EMPTY_RELEVANT_SET`：真实相关集合为空（`IDCG = 0`），不触发除零，单独计入 `empty_relevant_count`。
- `EMPTY_PREDICTIONS`：预测序列为空，指标记 `0.0` 并计入 `empty_predictions_count`。
- `ALL_NEGATIVE_BUCKET`：预测与相关集均非空但命中数为 `0`，计入 `all_negative_bucket_count`。

### 2.6 等温线抬升的向阳海拔温差折损与厚度裁决 (`sun_melt_adjudication`)
当 `freezing_level_m = F` 抬升时，海拔低于等温线的向阳冰段处于零上温度带。对每条进入重排的存活冰段，按下列确定性公式裁决其承担的加重折损：

$$\Delta h_m = \operatorname{clip}(F - E,\ 0,\ H_{\max}),\quad H_{\max}=600\text{m}$$
$$\Delta T_c = \frac{\Delta h_m}{1000}\,\Gamma,\quad \Gamma=6.5\,^\circ\text{C/km}\ (\text{可配置})$$

- 仅当归一化坡向 $a\in A_{\sun}$（默认 `{S, SW, SE}`）且 $\Delta T_c>0$ 时计折损；北坡或冰段位于等温线及以上时折损为 `0`（裁决码 `NOT_SUN_FACING` / `NO_ALTITUDE_THERMAL_DELTA`）。
- 厚度承载系数（系统裁决“折损落到哪些冰段”）：

$$B(t)=\operatorname{clip}\!\left(\frac{t_{\rm resilient}-t}{t_{\rm resilient}-t_{\rm thin}},\ 0,\ 1\right),\quad t_{\rm thin}=35\text{cm},\ t_{\rm resilient}=70\text{cm}$$

  - $t\le t_{\rm thin}$：薄冰全额承载 `THIN_ICE_FULL_PENALTY`（$B=1$），避免新近成冰的薄冰因新鲜度分虚高；
  - $t\ge t_{\rm resilient}$：冰厚充足的向阳线路裁决豁免 `THICK_ICE_RELIEVED_BY_RESERVE`（$B=0$），不被加重折损挤出终排；
  - 中间厚度线性分级 `THICKNESS_GRADED_BEARING`；厚度遥测缺失时保守按全额承载 `THICKNESS_UNKNOWN_CONSERVATIVE`。
- 计入重排得分的附加项（与 2.4 同一量纲，直接相减）：

$$S_{\text{final}} = S_{\text{2.4}} - c_{\sun}\,\Delta T_c\,I_{\sun}\,B(t),\quad c_{\sun}=0.045\ \text{分}/^\circ\text{C}$$

  每条终排线路输出 `altitude_delta_m`、`thermal_delta_c`、`sun_facing`、`thickness_bearing`、`sun_thermal_penalty`、`adjudication_code`；整单输出 `sun_adjudication` 裁决台账（含 `adjudicated_pitch_ids`）。策略字段位于 `crag_policy.json` 的 `sun_thermal_adjudication`，发布/回滚随策略版本一起冻结。

### 2.7 冰瀑封闭令与已发排序单放行 (`icefall_closure` / `icefall_schedule`)
- 封闭令 `ClosureOrder` 字段：`order_id`（幂等键）、`scope_type ∈ {PITCH, SECTOR, ASPECT, ALL}`、`targets`（线路 ID / 沟谷名 / 坡向码）、`issued_at_utc`（封闭令签发时间，允许晚到）、`received_at_utc`（到达登记时间）、`issued_by`、`reason`。
- 登记采用 SQLite WAL 追加表 `icefall_closure_orders` + SHA-256 哈希链（`order_hash` 链接前序），`closure_version` 为单调递增水位（等于最大 `seq_no`），`closure_hash` 为链头哈希；`order_id` 重复投递返回 `duplicate=True` 且不新增版本。
- 一次排单在入口处钉住 `ClosureSnapshot`，按作用域解析被封冰段并在精排前剔除，排除原因码 `ICEFALL_CLOSURE_ORDER_EXCLUDED`，并写入排单日志 `excluded_pitch_ids` 与元数据 `closure_version/closure_hash`；全部候选被封时返回 `status_code=ALL_CLOSED_BY_CLOSURE_ORDER` 与空 `final_schedule`，不触发空 Welford 批。
- **已出排序单**通过 `IceClimbPipeline.release_issued_schedule(order_or_result)`（别名 `enforce_issued_schedule`）按**当前**封闭快照重新放行：删除被封行、`final_rank` 重编号、追加 `release_enforcement` 审计块；输入文档与历史日志条目不被修改。
- **晚到记录语义**：携带旧 `issued_at_utc` 的封闭令只追加到单调链上（回执 `late_arrival=True` 仅作标记），只会扩大当前封闭集合；系统不存在删除/回滚封闭状态的路径，晚到记录不可能恢复封闭前的旧结果——历史排单日志保持原样作为台账证据，但任何重新放行的排序单都不得包含当前被封冰段。

### 2.8 排单运行的策略快照钉扎与半衰期一致性
- `IceClimbPipeline.rank_pitches` 在入口读取一次不可变 `PolicyVersionSnapshot`，并据此构造本次运行专用的 `MeltRerankPolicy`（含 `freshness_half_life_hours` 与向阳裁决参数）与 `SafetyModelWeights(temperature=...)`，以显式 `policy=`/`config_hash=`/`weights=` 参数传入下游服务；运行全程不得回读共享可变服务的当前策略。
- 因此并发发布或回滚导致 `CragPolicyVaultService` 经缓存失效把共享 `MeltAgeRerankService._policy` / `PitchSafetyRankerService._weights` 替换为新版本时，进行中的排单仍使用开单时钉住的单一半衰期：同单所有线路的 `freshness_decay = 2^{-age/H_pin}` 与 `config_hash`、日志 `policy_version`/`config_hash`、元数据 `half_life_hours` 严格一致；新策略只影响之后开的排单。
- 排单入口 `issue_melt_schedule` / CLI `schedule`（及 `run` 别名）/ `POST /api/v1/icefall/schedule` 输出 `MeltScheduleOrder`（`schedule_kind=MELT_TIMELINESS_RANKING_ORDER`，`schedule_id=SCH-<journal_entry_id>`）。

## 3. 错误码表
| 错误码 | 触发条件 | 对应模块 |
|---|---|---|
| `INVALID_WI_GRADE` | 攀登等级不在 `WI2..WI7` | `alpinist_ctx_prep` |
| `INVALID_FREEZING_ALTITUDE` | 冻结线海拔非有限数或越界 | `alpinist_ctx_prep` |
| `ZERO_VARIANCE_CONSTANT` | 特征列所有样本值相同 | `icethick_welford_norm` |
| `ALL_MASKED_QUEUE` | 批次内某行候选全部被掩码 | `pitch_safety_ranker` |
| `MELT_HAZARD_WINDOW_EXCLUDED` | 攀登时刻落入午后融冰半开窗 | `melt_age_rerank` |
| `STALE_VERSION_CONFLICT` | 发布/回滚携带过期版本号 | `crag_policy_vault` |
| `DB_PATH_UNWRITABLE` | 存储路径被普通文件阻断，切入内存降级 | `crag_wal_store` / `crag_policy_vault` |
| `JOURNAL_CHAIN_BROKEN` | 哈希链校验发现篡改或断链 | `icefall_rank_log` |
| `INVALID_CLOSURE_ORDER` | 封闭令缺 `order_id`、作用域非法或目标为空 | `icefall_closure` |
| `INVALID_SUN_THERMAL_POLICY` | 向阳折损参数越界（厚度阈值倒置、负衰减率等） | `sun_melt_adjudication` / `crag_policy_vault` |

### 3.1 业务原因码与排单状态
- `MELT_HAZARD_WINDOW_EXCLUDED`：攀登时刻落入午后融冰半开窗（既有）。
- `ICEFALL_CLOSURE_ORDER_EXCLUDED`：候选冰段命中当前生效的冰瀑封闭令（排单前剔除或已发单重新放行）。
- `ALL_CLOSED_BY_CLOSURE_ORDER`：一次排单的全部候选均被封闭令拦截，终排为空但结构完整、日志照记。
- 向阳裁决码：`NOT_SUN_FACING`、`NO_ALTITUDE_THERMAL_DELTA`、`THIN_ICE_FULL_PENALTY`、`THICK_ICE_RELIEVED_BY_RESERVE`、`THICKNESS_GRADED_BEARING`、`THICKNESS_UNKNOWN_CONSERVATIVE`。
