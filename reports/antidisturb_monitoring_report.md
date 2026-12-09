# 门店步态批次抗扰监控报告（可复查版）

- 报告生成时间（UTC）：`2026-12-09T00:30:13Z`　|　场景生成器：`store_antidisturb_scenarios_v1`　|　确定性种子：`20261208`
- 运行环境：Python 3.11.2 / Linux-7.0.14-orbstack-00380-ga7e0a2dc9535-aarch64-with-glibc2.36 / CPU 10 核
- 评估入口：`OrthoticAbPipeline.evaluate_batch`（与 `POST /api/evaluate`、CLI `demo`/`degraded` 同一入口；本报告全部门店批次均经该入口执行，监控层为其旁挂的只读抗扰分析）
- 复放方式：`PYTHONPATH=src python3 -m orthotic_insole_ab.cli fault-replay --replay`

## 1. 结论与放行门限

| 验收门限 | 结果 |
| --- | --- |
| 三场景批次均走现有 evaluate_batch 入口且 shipped 样例裁决符合预期 | ✅ 通过 |
| 尖峰门店局部降权后其余门店贡献摘要不变（隔离不变式） | ✅ 通过 |
| 目标门店权重降至配置值 0.25，其余门店权重保持 1.0 | ✅ 通过 |
| 零退改空臂 ZERO_VARIANCE 稳定收敛且三次归约/重放摘要一致 | ✅ 通过 |
| 边界裁定选中平衡策略 P3_balanced_run_weight | ✅ 通过 |
| 平衡边界在塌陷前且延迟≤预算内检出缓慢退改 | ✅ 通过 |
| 严格硬丢弃策略被证伪：塌陷前漏报（边界取舍证据） | ✅ 通过 |
| 三场景与 shipped 回归的哈希链账本全部校验有效 | ✅ 通过 |
| 尖峰场景经 HTTP POST /api/evaluate 复算结果与进程内入口一致 | ✅ 通过 |
| 性能预算全部门限通过（p99 尾延迟 / RSS 峰值 / 吞吐下限 / 旁挂开销） | ✅ 通过 |

**总结论：全部硬门限通过，报告可复查、可重放。**

三条业务对抗场景的处置结论：

1. **单店尖峰隔离**：`CLINIC-SP-01` 探头连续甩出 6 个踩压尖峰（1 段连续运行，最大 robust z=25.335186），该门店读数权重 1.0 → **0.25**，尖峰点权重 → 0.1；其余 3 家门店权重恒为 1.0、贡献摘要与引擎判定指纹逐字节不变（`invariance_ok=True`）。
2. **零方差空臂**：`remake_zero_arm:CLINIC-ZV-05` 连续 72 个零退改读数，各检查点状态均为 `ZERO_VARIANCE`、方差恒为 0；三次独立归约摘要一致（`20f1b29eb11fdb36d825`），空切片状态 `EMPTY_SLICE`，重放摘要 `72bd8c1ddaff2f1911d61a02fea4abbd85de343ea0def8c94fe9575fb720cbce` 可核对。
3. **抗扰边界裁定**：网格 5 个策略中 2 个可行；裁定边界 **`P3_balanced_run_weight`**（BD-123F4FB4188BE4F8），在塌陷索引 66 前于索引 49（`FM-T049`）检出缓慢退改抬头，延迟 13 会话、领先塌陷 17 会话；严格硬丢弃策略 P1/P2 塌陷前完全漏报，无滤波 P0 尖峰压制为 0。

## 2. 备赛高峰性能预算（吞吐不低于现值、尾延迟与内存守上限）

高峰批规模 **4000** 会话/批（确定性生成，批次 SHA-256 `1912a29954ec6a7d…`），预热 1 轮、计时 15 轮，被测对象为未改动的现有 `evaluate_batch` 入口（每轮含路由、SRM、Welch、IPS、熔断裁决与账本追加）。

| 指标 | 实测 | 预算上限/下限 | 门限 |
| --- | --- | --- | --- |
| 整批吞吐（中位数批时延折算） | 5921.5 会话/s | ≥ 1500.0 会话/s | ✅ 通过 |
| 整批吞吐（总轮次聚合） | 5809.1 会话/s | 参考值 | — |
| 单批时延 p50 | 675.5 ms | — | — |
| 单批尾延迟 p95 | 765.93 ms | — | — |
| 单批尾延迟 p99 | 765.93 ms | ≤ 1500.0 ms | ✅ 通过 |
| 单批最大时延 max | 765.93 ms | ≤ 2500.0 ms | ✅ 通过 |
| 进程峰值 RSS（ru_maxrss） | 82.1 MB | ≤ 256.0 MB | ✅ 通过 |
| 单批 tracemalloc 峰值 | 17.68 MB | ≤ 128.0 MB | ✅ 通过 |
| 监控旁挂层耗时占比（p50） | 0.0078 | ≤ 0.1 | ✅ 通过 |

**现值无回归比对（聚合吞吐，跨复测稳定信号）**：记录现值 5582.2 会话/s（2026-12-09T00:21:01Z）→ 本次 5809.1 会话/s，比值 1.0406（容差带 ±5%；中位批折算比值 1.0099）：✅ 通过。

说明：抗扰监控以旁挂分析方式运行，不在 `evaluate_batch` 热路径内注入额外计算；上方「监控旁挂层耗时占比」量化了新增分析的相对成本。完整逐轮时延样本见 `artifacts/perf_result.json`。

## 3. 场景一：单门店连续踩压尖峰 → 只降该店权重，其余门店判定不变

| 门店 | 会话数 | 稳健中心 kPa | 稳健尺度 kPa | 最大|z| | 连续尖峰段 | 尖峰点数 | 门店权重 | 确认运行证据 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| CLINIC-SP-01 | 48 | 217.55 | 16.7534 | 25.335186 | 1 | 6 | 0.25 | run[20..25] n=6 zmax=25.335186 peak=642.0kPa |
| CLINIC-OK-02 | 24 | 207.4 | 10.8971 | 1.927116 | 0 | 0 | 1.0 | 无确认连续运行 |
| CLINIC-OK-03 | 24 | 206.65 | 9.3404 | 2.093063 | 0 | 0 | 1.0 | 无确认连续运行 |
| CLINIC-OK-04 | 24 | 213.55 | 15.7897 | 1.124151 | 0 | 0 | 1.0 | 无确认连续运行 |

| 门店 | 扰动目标 | 权重 | 逐点权重全 1 | 原始贡献摘要 | 加权贡献摘要 | 摘要 | 现有引擎判定指纹 | 引擎裁决 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| CLINIC-SP-01 | 是 | 0.25 | 否 | 7f42808518b5ca23 | 64d712e6270b6efc | 改变 | 34bb7de7e0f6778f4fe8 | HEALTHY |
| CLINIC-OK-02 | 否 | 1.0 | 是 | 4a88490b34e31f61 | 4a88490b34e31f61 | 不变 | e7e75dd5d8b2efd2dc39 | HEALTHY |
| CLINIC-OK-03 | 否 | 1.0 | 是 | 4bebe19d3625e6b4 | 4bebe19d3625e6b4 | 不变 | 6ddb952c9fd8112c72d2 | HEALTHY |
| CLINIC-OK-04 | 否 | 1.0 | 是 | 35fdbd4330f27249 | 35fdbd4330f27249 | 不变 | f5d7ff166f1466a20dba | HEALTHY |

跨店汇总压强均值：原始 229.2842 kPa → 局部降权后 211.5886 kPa（尖峰店的抬升贡献被隔离，`target_pressure_influence_reduced=True`）；退改率汇总 0.0 → 0.0。

现有入口裁决（`store_batch_spike_localized_20261208`，n=120）：状态 `HEALTHY`，SRM `OK`（p=0.366），引擎 OOD 拒识会话 6 个：`SP-01-T020, SP-01-T021, SP-01-T022, SP-01-T023, SP-01-T024, SP-01-T025`（与监控尖峰运行相互印证，属于既有 OOD 安全层）；账本链校验 `valid=True`（1 条）。
HTTP 入口 parity：`http://POST /api/evaluate` → HTTP 200，状态 `HEALTHY` / SRM `OK`，`parity_ok=True`。

处置凭证：`DISP-E4A0E6B68DB8C3A0`（详见 `artifacts/dispositions.json`）。隔离性的可复查判据：对每个非目标门店，其判定指纹仅由本店会话计算，权重映射中 `clinic_weight=1.0` 且逐点权重全为 1，因此加权前后贡献摘要严格相等；该不变式同时由 `tests/test_store_antidisturb.py` 断言。

## 4. 场景二：连续零退改空臂的零方差收敛与可重放核对

| 累计样本 n | 均值 | 总体方差 | 样本方差 | 安全标准差 sqrt(var+eps) | 状态 |
| --- | --- | --- | --- | --- | --- |
| 12 | 0.0 | 0e+00 | 0e+00 | 1.000e-06 | ZERO_VARIANCE |
| 24 | 0.0 | 0e+00 | 0e+00 | 1.000e-06 | ZERO_VARIANCE |
| 36 | 0.0 | 0e+00 | 0e+00 | 1.000e-06 | ZERO_VARIANCE |
| 48 | 0.0 | 0e+00 | 0e+00 | 1.000e-06 | ZERO_VARIANCE |
| 60 | 0.0 | 0e+00 | 0e+00 | 1.000e-06 | ZERO_VARIANCE |
| 72 | 0.0 | 0e+00 | 0e+00 | 1.000e-06 | ZERO_VARIANCE |

- 现有入口遥测：`telemetry.remake_stats.status = ZERO_VARIANCE`，remake 方差 = 0e+00；批次裁决 `HEALTHY`，账本链 `valid=True`。
- 空切片隔离：护栏回放切片 `zero_remake_empty_arm`（0 条记录）状态 `EMPTY_SLICE`，不执行 0/0 计算。
- 重复归约：3 次独立 Welford 归约摘要分别为 `20f1b29eb11fdb36d825` / `20f1b29eb11fdb36d825` / `20f1b29eb11fdb36d825`，`stable_across_repeats=True`；检查点收敛摘要 `b2446c0925c3b3e4d536`；本场景重放摘要 `72bd8c1ddaff2f1911d61a02fea4abbd85de343ea0def8c94fe9575fb720cbce`。
- 解读：零退改空臂不是异常，而是方差为 0 的稳定切片；系统按 SPEC `ZERO_VARIANCE` 契约返回 `z=0`、`ci_width=0` 安全值，不产生熔断/告警抖动，且所有摘要由确定性规范 JSON 哈希给出，可在任意机器上重放核对。

## 5. 场景三：抗扰边界裁定——压住尖峰但不漏掉发泡塌陷前的缓慢退改抬头

| 策略 | 说明 | 压力门限 | 事件通道 | 尖峰压制 | 对照误报 | 告警索引 | 延迟(会话) | 塌陷前检出 | 可行 | 不可行原因 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| P0_raw_no_filter | 原始读数不滤波 | 无 | preserve | 0/6 (0%) | 0 | 49 | 13 | 是 | ❌ 未通过 | SPIKE_SUPPRESSION 0.000<0.95 |
| P1_strict_hard_drop | 严格门限硬丢弃（z=2.5，含退改事件） | z≥2.5 | hard_drop | 6/6 (100%) | 0 | 未检出 | — | 否 | ❌ 未通过 | DRIFT_NOT_DETECTED |
| P2_moderate_hard_drop | 中等门限硬丢弃（z=3.0，含退改事件） | z≥3 | hard_drop | 6/6 (100%) | 0 | 未检出 | — | 否 | ❌ 未通过 | DRIFT_NOT_DETECTED |
| P3_balanced_run_weight | 平衡边界：连续尖峰确认+门店局部降权，退改证据保留 | z≥4 | preserve | 6/6 (100%) | 0 | 49 | 13 | 是 | ✅ 通过 | — |
| P4_lenient_run_weight | 宽松边界：z=6.0 仅降权极端连续尖峰 | z≥6 | preserve | 6/6 (100%) | 0 | 49 | 13 | 是 | ✅ 通过 | — |

**裁定规则**：在满足尖峰压制率>=0.95、塌陷前检出慢退改抬头、零方差/对照门店零误报的可行策略中，选择慢退改检出延迟最小者；并列时选择更严格的压力门限。

**裁定结果**：`P3_balanced_run_weight`，决策号 `BD-123F4FB4188BE4F8`，证据摘要 `c7605a04f848cad80de6`。

> 网格 5 个边界策略中，2 个同时满足尖峰压制率>=95%、零误报、塌陷(索引66)前检出且延迟<=20 会话。选中 P3_balanced_run_weight（z=4.0，连续3点确认，退改事件通道保留）：慢退改抬头于索引 49（FM-T049）告警，较 onset 36 延迟 13 个会话、领先塌陷 17 个会话；尖峰压制 6/6。更严的 P1/P2 硬丢弃会把缓慢抬升期的退改证据连同压力读数一起丢弃，导致塌陷前漏报；P0 不滤波则无法压制尖峰。边界裁定为：压力通道用 z=4 + 连续运行确认做门店级局部降权，退改事件通道永不做点式剔除，漂移由滚动窗口累计证据裁决。

现有评估入口对该批次的裁决为 `TRIPPED`（触发原因：`BLISTER_RATE_SURGE:0.1515>0.0600; REMAKE_RATE_SURGE:0.2121>0.0800; BLISTER_Z_EXCEEDED:3.894>2.500`），即业务层熔断已对整批退改率飙升生效；新增边界监控的价值在于**提前 17 个采集会话**在塌陷前给出门店级缓慢抬头预警与处置依据，并证明严格滤波会把这一早期信号连同干扰一起删除。账本链 `valid=True`。

## 6. 处置依据与审计链

| 处置凭证号 | 代码 | 范围门店 | 级别 | 处置事项 | 证据摘要 |
| --- | --- | --- | --- | --- | --- |
| DISP-E4A0E6B68DB8C3A0 | CLINIC_SPIKE_WEIGHT_DOWN | CLINIC-SP-01 | WARNING_LOCALIZED | 单门店探头连续踩压尖峰：仅下调该门店读数权重 | 64bca41cbfb033de63ec |
| DISP-AA89297893CDEE19 | ZERO_VARIANCE_HOLD | CLINIC-ZV-05 | INFO_STABLE | 连续零退改空臂：零方差安全收敛，指标可重放 | 872bd79a74bac706de7c |
| DISP-67D2072A8E0C6369 | SLOW_DRIFT_BOUNDARY_WARN | CLINIC-FM-06 | WARNING_PRE_COLLAPSE | 发泡塌陷前缓慢退改抬头：平衡边界提前告警并留证 | 6928f6d652615b7f74a1 |
| DISP-711A67E3CD8C3AD7 | ANTI_DISTURBANCE_BOUNDARY_ADJUDICATED | ALL_STORES | POLICY_RULING | 抗扰边界裁定：尖峰压制与慢退改检出的帕累托取舍 | 8ed9f907f277199a5a14 |

每条处置均携带确定性证据摘要（规范 JSON 的 SHA-256 前 20 位），完整证据体见 `artifacts/dispositions.json` 与 `artifacts/scenario_results.json`；评估入口自身的分流/熔断凭证写入 SHA-256 哈希链账本，三个场景管线账本校验全部 `valid=true`，可用 `PYTHONPATH=src python3 -m orthotic_insole_ab.cli verify-ledger --export /tmp/ledger.json` 复核（演示库）。

## 7. 复查与重放指南

```bash
# 1) 全量测试（现有 54 用例 + 新增门店抗扰 12 用例，共 66）
PYTHONPATH=src python3 -m unittest discover -s tests -p 'test_*.py'

# 2) 重新生成全部场景产物与本报告（确定性种子 + 实测性能）
PYTHONPATH=src python3 -m orthotic_insole_ab.cli fault-replay --out reports

# 3) 只做确定性重放核对：重算三场景摘要并与已提交产物比对
PYTHONPATH=src python3 -m orthotic_insole_ab.cli fault-replay --replay --out reports

# 4) 独立性能预算基准（默认 4000 会话/批、15 轮）
PYTHONPATH=src python3 -m orthotic_insole_ab.cli bench --out reports

# 5) 任意门店批次走现有评估入口
PYTHONPATH=src python3 -m orthotic_insole_ab.cli run --input sample_data/gait_sessions_normal.json
```

产物清单（`reports/artifacts/`）：

- `inputs/spike_localized.json` / `zero_variance_empty_arm.json` / `slow_drift_foam_collapse.json`：确定性场景输入（种子 20261208，生成器 store_antidisturb_scenarios_v1）；
- `scenario_results.json`：三场景入口裁决、门店权重、判定指纹、零方差收敛、边界网格与每场景 `replay_digest`；
- `dispositions.json`：处置凭证与证据体；
- `perf_result.json` / `perf_baseline.json`：性能实测、预算门限与现值基线；
- `replay_check.json`：`--replay` 比对结果；`SHA256SUMS`：输入与核心产物校验和；`run_summary.json`：总门限状态。

## 8. 边界与适用范围

- 本报告为离线确定性演练与回放证据；场景数据由固定种子生成器构造，阈值集中在 `configs/antidisturb_policy.json` 与 `configs/antidisturb_budget.json`，可按门店真实标定调整后重跑。
- 抗扰监控层不修改现有分流/熔断语义，也不把权重注入 `evaluate_batch` 的热路径；门店降权作用于监控层的门店级加权聚合与处置裁决，现有引擎的 OOD 拒识与整批熔断继续作为独立安全层生效。
- 性能数字来自当前容器（见第 2 节环境）；预算上限为配置化 SLA，跨机器复查应以 `perf_baseline.json` 的同规模现值比对为准。
