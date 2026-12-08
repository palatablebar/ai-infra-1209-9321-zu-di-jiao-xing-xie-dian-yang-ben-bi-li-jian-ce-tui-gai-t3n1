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
