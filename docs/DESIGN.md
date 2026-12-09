# 足底矫形鞋垫方案推荐互斥分流与磨脚退改熔断引擎设计文档

## 1. 项目定位与核心目标
- **应用领域**：AI/ML - 搜索与推荐（A/B 实验分流与流量互斥熔断）
- **工程定位**：基于 Python 3.11 纯标准库构建的矫形鞋垫推荐在线分流、互斥仲裁、磨脚退改监控与自动熔断回切引擎，通过 SQLite WAL 事务版本锁与哈希链账本确保实验状态一致与可核验。
- **目标场景**：足底压力步态实验室及矫形鞋垫定制门店在发布新型碳纤维足弓垫、双密度楔形内衬与跟骨稳定杯推荐实验时，需要对患者步态会话执行零污染互斥分流，并在磨脚起泡或返工退改率超限时自动熔断回切至基线方案。

## 2. 系统模块划分与调用入口

| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `gait_req_router` | SHA-256 加盐确定性分桶与最大余额配额分流 | `CLI route` / `POST /api/route` | `src/orthotic_insole_ab/gait_req_router/` | `tests/test_gait_req_router.py` |
| `arch_mutex_matrix` | 互斥域显式优先级仲裁与 UTC 半开窗重叠检查 | `POST /api/route` | `src/orthotic_insole_ab/arch_mutex_matrix/` | `tests/test_arch_mutex_matrix.py` |
| `blister_srm_probe` | 卡方 SRM 比例失衡检验与 Welford 在线方差探测 | `POST /api/evaluate` | `src/orthotic_insole_ab/blister_srm_probe/` | `tests/test_blister_srm_probe.py` |
| `remake_breaker_gate` | 偏移 Softmax/LogSumExp、温度校准、OOD 拒识与熔断回切 | `POST /api/evaluate` | `src/orthotic_insole_ab/remake_breaker_gate/` | `tests/test_remake_breaker_gate.py` |
| `orthotic_uplift_eval` | Welch t 检验提升度置信区间与 IPS 纠偏 | `POST /api/evaluate` | `src/orthotic_insole_ab/orthotic_uplift_eval/` | `tests/test_orthotic_uplift_eval.py` |
| `insole_exp_registry` | SQLite WAL 乐观锁发版与 `config_hash` 缓存失效广播 | `POST /api/experiments/publish` | `src/orthotic_insole_ab/insole_exp_registry/` | `tests/test_insole_exp_registry.py` |
| `gait_ab_ledger` | SHA-256 哈希链审计账本、篡改校验与原子导出 | `GET /api/ledger/verify` | `src/orthotic_insole_ab/gait_ab_ledger/` | `tests/test_gait_ab_ledger.py` |
| `orthotic_guard_eval` | 护栏离线回放评测（空正例/全负例切片状态隔离） | `CLI eval` | `src/orthotic_insole_ab/orthotic_guard_eval/` | `tests/test_orthotic_guard_eval.py` |
| `store_antidisturb` | 门店连续尖峰局部降权、零方差空臂收敛重放、慢退改漂移边界裁定与抗扰报告编排 | `CLI bench` / `CLI fault-replay` / `CLI run` | `src/orthotic_insole_ab/store_antidisturb/` | `tests/test_store_antidisturb.py` |

## 3. 关键边界条件与防错设计

| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 同域多条实验规则同时命中同一足弓请求 | 按配置列表顺序覆盖导致结果随排列变化 | 采用 `(priority_rank, -bucket_span, experiment_id)` 显式排序仲裁并输出被压制规则清单 | `src/orthotic_insole_ab/arch_mutex_matrix/service.py` | `tests/test_arch_mutex_matrix.py::TestArchMutexMatrix::test_priority_order_invariant_to_rule_shuffle` |
| 生效时间窗接壤与跨时区版本重叠 | 相邻窗口误判冲突或重叠版本同时生效 | 统一归一 UTC 并采用严格半开区间 `[effective_start, effective_end)` 计算重叠窗口 | `src/orthotic_insole_ab/arch_mutex_matrix/service.py` | `tests/test_arch_mutex_matrix.py::TestArchMutexMatrix::test_utc_half_open_schedule_overlap_detection` |
| 并发发版或陈旧请求覆写当前实验快照 | 旧版本静默覆盖新版本或已熔断状态 | `BEGIN IMMEDIATE` 事务内比对单调 `expected_version`，冲突抛出版本冲突错 | `src/orthotic_insole_ab/insole_exp_registry/service.py` | `tests/test_insole_exp_registry.py::TestInsoleExpRegistry::test_optimistic_lock_rejects_stale_version` |
| 极端风险 Logits（`±500`）指数溢出 | `math.exp` 上溢或下溢导致 `NaN`/`Inf` | 减去局部最大值后执行偏移 LogSumExp 与 Softmax，并对账 `Decimal` 参考基线 | `src/orthotic_insole_ab/remake_breaker_gate/service.py` | `tests/test_remake_breaker_gate.py::TestRemakeBreakerGate::test_shifted_softmax_logsumexp_extreme_logits` |
| 磨脚率高基线微扰或全常数切片方差归约 | 大常数下方差灾难性抵消为负或零方差除零 | Welford 单趟在线归约更新均值与 $M_2$，并在 `sqrt(var + eps)` 内加稳定下界 | `src/orthotic_insole_ab/blister_srm_probe/service.py` | `tests/test_blister_srm_probe.py::TestBlisterSrmProbe::test_welford_large_offset_and_zero_variance_stability` |
| 全负例或空正例足弓切片护栏评测 | `0/0` 异常或以高准确率掩盖零召回 | 显式划分 `ALL_NEGATIVE_SLICE` / `NO_PREDICTED_POSITIVE` / `EMPTY_SLICE` 状态码并安全输出 PR-AUC | `src/orthotic_insole_ab/orthotic_guard_eval/service.py` | `tests/test_orthotic_guard_eval.py::TestOrthoticGuardEval::test_empty_positive_and_all_negative_slices` |
| 分布外畸变步态传感读数盲目放行 | 未校准模型给出高置信错判触发错误鞋垫推荐 | 温度缩放校准降低 ECE，结合 Helmholtz 自由能与足底压 Z-范数触发 OOD 拒识回切基线 | `src/orthotic_insole_ab/remake_breaker_gate/service.py` | `tests/test_remake_breaker_gate.py::TestRemakeBreakerGate::test_temperature_calibration_and_helmholtz_ood_rejection` |
| 实验升版或熔断后下游沿用旧缓存 | 分流仲裁与账本摘要读到过期规则 | `insole_exp_registry` 计算规范 `config_hash` 并向 `arch_mutex_matrix`、`remake_breaker_gate`、`gait_ab_ledger` 广播失效 | `src/orthotic_insole_ab/insole_exp_registry/service.py` | `tests/test_insole_exp_registry.py::TestInsoleExpRegistry::test_config_hash_invalidation_broadcast` |
| 单门店探头连续踩压尖峰污染跨店指标，或严格滤波漏掉发泡塌陷前缓慢退改抬头 | 全局滤波要么被单店尖峰带偏，要么把早期弱退改信号当噪声删除；整批熔断又无法定位到门店 | 监控层用中位数/MAD+连续运行确认只下调目标门店权重（0.25/尖峰点 0.1），其余门店贡献摘要与引擎指纹严格不变；漂移走滚动窗口累计证据且事件通道不做点式剔除；5 策略网格按压制率/提前量/误报裁定 z=4 平衡边界并出 `DISP-` 凭证 | `src/orthotic_insole_ab/store_antidisturb/service.py` | `tests/test_store_antidisturb.py::TestSpikeLocalization` / `TestBoundaryAdjudication` |
| 连续零退改空臂形成零方差，重放结果随运行漂移 | 除零、告警抖动或报告不可复查 | 检查点 Welford 全 `ZERO_VARIANCE`、3 次重复摘要一致；固定种子生成器 + 规范 JSON `replay_digest` + SHA256SUMS，`fault-replay --replay` 重算比对 | `src/orthotic_insole_ab/store_antidisturb/{service,scenarios,runner}.py` | `tests/test_store_antidisturb.py::TestZeroVarianceConvergence` / `TestReportRunnerAndCli` |
| 备赛高峰新增监控导致整批评测吞吐回退或尾延迟/内存越界 | 报告能力拖慢生产评估入口 | 监控保持旁挂、不进入 `evaluate_batch` 热路径；`cli bench` 实测 4000 会话/批 15 轮的 p99/RSS/tracemalloc/吞吐与旁挂占比，对照 `antidisturb_budget.json` 硬门限与 `perf_baseline.json` 现值（5% 聚合吞吐容差），失败退出码 1 | `src/orthotic_insole_ab/store_antidisturb/runner.py` | `tests/test_store_antidisturb.py::TestReportRunnerAndCli::test_cli_bench_command_gates_pass_at_small_scale` |

## 4. 核心一致性与工程不变式
- **版本单调与传播一致性**：注册表版本严格递增且受 `BEGIN IMMEDIATE` 锁保护；每次发版或熔断切换均生成新的 `config_hash`，并触发下游仲裁矩阵、熔断闸门与审计账本的缓存失效。
- **流量守恒与哈希链完整性**：各实验臂桶宽度按最大余额法严格相加等于层总桶宽；每次分流裁决与熔断凭证均顺序串联至 SHA-256 哈希链，任意历史条目被改动均可被 `verify_chain` 精确检出。
- **降级只读兜底**：当数据库路径位于不可写父路径时，存储层自动降级为内存或临时原子快照运行而不崩溃。

## 5. 当前范围与运行边界
- 全栈基于 Python 3.11 标准库实现，零第三方依赖，离线自足运行。
- 当前版本面向离散步态统计特征与风险 Logits 评分向量执行分流与熔断裁决，不包含原始足底压电传感器硬件驱动采集。
- `store_antidisturb` 为离线批次回放/监控报告层：它通过现有 `evaluate_batch` 入口取裁决，自身不接管在线分流、不向热路径注入权重；场景数据为固定种子合成演练集，阈值与性能预算在 `configs/antidisturb_*.json` 中配置化，交付物为 `reports/antidisturb_monitoring_report.md` 及 `reports/artifacts/` 可复查证据。
