# 足底矫形鞋垫推荐互斥分流与磨脚退改熔断引擎规格契约 (`SPEC`)

## 1. 数据结构与输入契约

### 1.1 `GaitSessionRequest`
| 字段 | 类型 | 单位/约束 | 说明 |
|---|---|---|---|
| `session_id` | `str` | 非空唯一标识 | 步态采集会话编号 |
| `patient_key` | `str` | 非空字符串 | 患者分流哈希主键 |
| `clinic_id` | `str` | 非空字符串 | 门店/康复中心编号 |
| `foot_arch_type` | `str` | `flat_pes_planus` / `overpronated_medial` / `neutral_arch` / `high_cavus` | 足弓分类 |
| `pronation_deg` | `float` | 正常范围 `[-10.0, 25.0]` 度 | 距下关节旋前角 |
| `heel_peak_kpa` | `float` | `> 0.0` kPa | 足跟峰值压强 |
| `metatarsal_peak_kpa` | `float` | `> 0.0` kPa | 跖骨头峰值压强 |
| `navicular_drop_mm` | `float` | `>= 0.0` mm | 舟骨下降位移 |
| `risk_logits` | `list[float]` | 长度 4 | 风险四分类原始 Logits `[舒适, 轻度摩擦, 磨脚起泡, 严重退改]` |
| `requested_at_utc` | `str` | ISO-8601 UTC (`Z` 或 `+00:00`) | 请求时间戳 |

## 2. 核心数学公式与容限

### 2.1 确定性哈希分桶与配额守恒
$$b = \text{int}(\text{SHA256}(\text{salt} + ":" + \text{layer\_id} + ":" + \text{patient\_key})[:16], 16) \bmod N_{\text{buckets}}$$
其中默认 $N_{\text{buckets}} = 10000$。臂配额整数分配采用最大余额法（Hamilton Method），保证：
$$\sum_{k} w_k^{\text{buckets}} = W_{\text{layer}}$$

### 2.2 互斥调度半开区间重叠判定
将所有生效时间窗转换至 UTC 秒级时间戳 $[s_i, e_i)$（严格左闭右开）。两规则 $A, B$ 时间重叠当且仅当：
$$\max(s_A, s_B) < \min(e_A, e_B)$$
因此相邻窗口 $[t_0, t_1)$ 与 $[t_1, t_2)$ 不构成冲突。

### 2.3 Pearson 卡方 SRM 与正则化不完全 Gamma $p$ 值
$$\chi^2 = \sum_{i=1}^{m} \frac{(O_i - E_i)^2}{E_i}, \quad \text{df} = m - 1, \quad p = Q\left(\frac{\text{df}}{2}, \frac{\chi^2}{2}\right)$$
当任一期望频数 $E_i \le 0$ 时返回错误状态码 `ZERO_EXPECTED_COUNT`，不执行除零。

### 2.4 Welford 单趟在线方差与安全标准化
$$\delta_n = x_n - \mu_{n-1}, \quad \mu_n = \mu_{n-1} + \frac{\delta_n}{n}, \quad M_{2,n} = M_{2,n-1} + \delta_n (x_n - \mu_n)$$
$$\sigma^2 = \max\left(0, \frac{M_{2,n}}{n - d}\right), \quad z = \frac{x - \mu_n}{\sqrt{\sigma^2 + \varepsilon}}, \quad \varepsilon = 10^{-12}$$

### 2.5 偏移 LogSumExp、温度校准与 Helmholtz 自由能 OOD 拒识
令 $m = \max_k z_k$：
$$\text{LogSumExp}(z) = m + \log \sum_k \exp(z_k - m), \quad P_T(y=k|x) = \frac{\exp((z_k - m)/T)}{\sum_j \exp((z_j - m)/T)}$$
与 60 位高精度 `Decimal` 参考实现的绝对误差容限：$\text{atol} < 10^{-6}$。
Helmholtz 自由能定义为：
$$E_T(x) = -T \cdot \text{LogSumExp}(z / T)$$
当 $E_T(x) > \tau_{\text{energy}}$ 或步态特征对角归一化距离 $\|z_{\text{feat}}\|_2 > \tau_{\text{ood}}$ 时触发 `OOD_BIOMECH_REJECTED` 并回切基线臂。

### 2.6 Welch 双样本 t 检验与自由度
$$t = \frac{\bar{X}_1 - \bar{X}_0}{\sqrt{\frac{s_1^2}{n_1} + \frac{s_0^2}{n_0}}}, \quad \nu = \frac{\left(\frac{s_1^2}{n_1} + \frac{s_0^2}{n_0}\right)^2}{\frac{(s_1^2/n_1)^2}{n_1 - 1} + \frac{(s_0^2/n_0)^2}{n_0 - 1}}$$

## 3. 错误码与退化状态表

| 状态码 / 错误码 | 触发场景 | 处理策略 |
|---|---|---|
| `INVALID_PAYLOAD` | 请求体 JSON 格式错误或缺少必需字段 | HTTP 400 / 抛出 `ValueError` |
| `VERSION_CONFLICT` | 发版或熔断提交的 `expected_version` 落后于库内当前版本 | 事务回滚，拒绝覆写 |
| `SCHEDULE_OVERLAP` | 同域同桶范围存在半开时间窗重叠的激活实验 | 标记重叠窗口并按优先级仲裁 |
| `OOD_BIOMECH_REJECTED` | 步态传感读数或自由能超出 OOD 门限 | 拒绝实验方案，自动回切基线臂 |
| `BREAKER_TRIPPED` | 磨脚率、退改率或 SRM 异常超过策略阈值 | 熔断实验层并生成回切凭证 |
| `ALL_NEGATIVE_SLICE` | 评测切片无正例标签且无预测正例 | 返回安全指标与显式切片标记 |
| `EMPTY_SLICE` | 评测切片样本数为 0 | 返回空态标记，不执行 `0/0` 计算 |
| `ZERO_VARIANCE` | 样本序列方差为 0 或样本数不足 | 返回 `z=0.0` / `ci_width=0.0` 安全值 |

## 4. 门店抗扰监控扩展契约 (`store_antidisturb`)

新增子包为**旁挂只读监控层**，不改变 `evaluate_batch` 的输入输出语义与热路径；所有门店批次仍通过 `OrthoticAbPipeline.evaluate_batch`（即 `POST /api/evaluate`）执行，监控层消费同一批次并复用 `WelfordAccumulator` / `BlisterSrmProbeService` / `RemakeBreakerGateService` 产出门店级证据。

### 4.1 稳健尖峰确认与门店局部权重

对每个 `clinic_id` 按批次内采集顺序取其压强序列 $x_i$，以中位数与 MAD 估计稳健中心/尺度（含传感器噪声地板 $s_{\min}$）：

$$c=\operatorname{median}(x),\quad s=\max(1.4826\cdot\operatorname{median}|x-c|,\ s_{\min}),\quad z_i=\frac{x_i-c}{s}$$

当 $|z_i|\ge z_{\text{spike}}$（默认 4.0）的点形成长度 $\ge r_{\min}$（默认 3）的**连续运行**时判定 `CONSECUTIVE_PROBE_SPIKE_RUN`：目标门店聚合权重 $w_c:1.0\to0.25$，运行内逐点读数权重 $w_i=0.1$；孤立离群点（运行长度不足）保持权重 1.0。其余门店 $w_c=1.0$ 且逐点权重全 1，其加权贡献摘要与原始摘要使用同一规范投影（`clinic_id,n,mean,rate,weight_sum` 的 SHA-256 前 16 位），故摘要严格相等；门店引擎判定指纹覆盖会话 ID 序列、裁决状态/原因、率、OOD ID 与 Welford 状态（不含墙钟时间戳）。

### 4.2 零方差空臂收敛与重放

对连续零 `remake_requested` 序列在 $n\in\{12,24,36,48,60,72\}$ 检查点执行单趟 Welford 归约，全部检查点必须为 `ZERO_VARIANCE`、$\mu=0$、$M_2=0$、$\sigma^2=0$、$\text{safe\_std}=\sqrt{\varepsilon}=10^{-6}$；以 3 次独立归约的规范摘要一致性作为 `stable_across_repeats`，以检查点序列摘要作为 `convergence_digest`。场景输入由种子 `20261208` 的确定性 LCG 生成器（`store_antidisturb_scenarios_v1`）构造，`replay_digest` 覆盖输入 SHA-256、权重、贡献/判定摘要、零方差检查点、边界网格与处置 ID；`fault-replay --replay` 重算并逐场景比对。

### 4.3 慢退改漂移检测与边界裁定网格

漂移通道使用尾部滚动窗口（默认 $W=12$、`min_events=3`、窗口退改率 $>0.08$）返回首个告警索引；另附 CUSUM 序列作证据。对 5 个候选边界策略（`P0_raw_no_filter`、`P1_strict_hard_drop` z=2.5、`P2_moderate_hard_drop` z=3.0、`P3_balanced_run_weight` z=4.0+连续确认+事件保留、`P4_lenient_run_weight` z=6.0）统一评分：尖峰压制率（真值尖峰点中有效权重 $<0.5$ 的比例，门限 0.95）、对照零事件时间线误报数（必须 0）、相对真值 onset/collapse 的告警索引与延迟（必须塌陷前且延迟 $\le20$ 会话）。可行策略中取检出延迟最小者，并列取更严压力门限；裁定结果、网格评分与理由写入 `BoundaryDecision`（`BD-` 哈希号）与 `DispositionRecord`（`DISP-` 哈希号）。

### 4.4 性能预算门限 (`configs/antidisturb_budget.json`)

| 门限 | 默认值 | 测量方式 |
|---|---|---|
| `max_batch_p99_ms` | 1500 ms | 4000 会话/批、1 预热 + 15 计时轮，最近秩 p99 |
| `max_batch_max_ms` | 2500 ms | 每轮 `evaluate_batch` 墙钟最大值 |
| `max_peak_rss_mb` | 256 MB | `resource.getrusage(RUSAGE_SELF).ru_maxrss` |
| `max_tracemalloc_peak_mb` | 128 MB | 单独一轮 `tracemalloc` 峰值（不干扰计时轮） |
| `min_throughput_sessions_per_s` | 1500 | $N/\text{p50 批时延}$ |
| `monitor_sidecar_share_max` | 0.10 | 监控旁挂层 p50 耗时 / 入口 p50 耗时 |
| `no_regression_tolerance` | 0.05 | 与 `reports/artifacts/perf_baseline.json` 同规模聚合吞吐比值 ≥ 1−tol |

### 4.5 新增处置/门限代码

| 代码 | 触发场景 | 处置与留证 |
|---|---|---|
| `CLINIC_SPIKE_WEIGHT_DOWN` | 单店连续压力尖峰运行确认 | 仅下调该店权重；证据含运行区间、robust z、权重前后值与隔离不变式摘要 |
| `ZERO_VARIANCE_HOLD` | 连续零退改空臂 | 维持 HOLD 不告警；记录检查点、重复摘要与空切片 `EMPTY_SLICE` 状态 |
| `SLOW_DRIFT_BOUNDARY_WARN` | 平衡边界在塌陷前检出缓慢退改抬头 | 下发垫层巡检/退改复核处置；记录告警索引、延迟与领先塌陷会话数 |
| `ANTI_DISTURBANCE_BOUNDARY_ADJUDICATED` | 网格评分完成边界取舍 | 固化参数与拒绝极端滤波的依据，附全网格评分与决策哈希 |
| `PERF_BUDGET_BREACH`（CLI 退出码 1） | 任一性能预算门限或现值无回归比对失败 | `perf_result.json` 记录实测/预算与门限布尔值，报告门限表标红 |
