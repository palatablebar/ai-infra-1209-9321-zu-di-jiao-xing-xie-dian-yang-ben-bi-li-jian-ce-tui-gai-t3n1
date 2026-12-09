> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 足底矫形鞋垫方案推荐互斥分流与磨脚退改熔断引擎 (`orthotic_insole_ab`)

面向足底压力步态实验室与矫形鞋垫定制推荐系统的纯 Python 3.11 标准库 A/B 实验分流、互斥层仲裁与磨脚退改自动熔断引擎。

## 核心能力

- **确定性互斥分流 (`gait_req_router`)**：基于 SHA-256 加盐哈希对步态会话进行 10,000 桶确定性路由，并使用最大余额法保证各实验臂流量配额精确守恒。
- **互斥域优先级仲裁 (`arch_mutex_matrix`)**：独立于规则录入顺序的显式优先级仲裁，结合 UTC 半开区间 `[start, end)` 检测版本生效时间窗重叠。
- **SRM 与磨脚方差探测 (`blister_srm_probe`)**：Pearson 卡方样本比例失衡检验（自研正则化不完全 Gamma P 值计算）与 Welford 单趟在线方差归约，避免大偏移抵消与零方差除零。
- **磨脚退改自动熔断 (`remake_breaker_gate`)**：基于偏移 LogSumExp/Softmax、温度缩放概率校准（降低 ECE）与 Helmholtz 自由能分布外（OOD）拒识，触发磨脚或退改率飙升时自动熔断并回切基线控制组。
- **提升度与护栏评估 (`orthotic_uplift_eval` / `orthotic_guard_eval`)**：Welch 双样本 t 检验置信区间与 IPS 纠偏，配合空正例/全负例切片状态隔离，避免不平衡切片指标假高或 `0/0` 异常。
- **版本并发锁与审计账本 (`insole_exp_registry` / `gait_ab_ledger`)**：SQLite WAL + `BEGIN IMMEDIATE` 乐观锁阻止陈旧版本覆盖，发版/熔断时联动 `config_hash` 失效下游缓存，并将分流与熔断凭证写入 SHA-256 哈希链账本（支持原子导出与篡改校验）。
- **门店抗扰监控与边界裁定 (`store_antidisturb`)**：固定种子确定性回放三类门店对抗批次（单店连续踩压尖峰、连续零退改空臂零方差、发泡塌陷前缓慢退改抬头），以中位数/MAD 稳健包络 + 连续运行确认实现**门店级局部降权**（目标店权重 0.25、尖峰点 0.1，其余门店贡献摘要与引擎判定指纹严格不变）；Welford 零方差检查点 + 三次重复摘要支持稳定收敛与重放核对；对 5 档滤波策略做尖峰压制/慢漂移检出/误报网格评分，裁定抗扰边界并生成带证据摘要的处置凭证。性能 `bench` 守 p99 尾延迟、RSS/tracemalloc 内存与吞吐下限预算，并与 `perf_baseline.json` 现值比对。最终产物为 `reports/antidisturb_monitoring_report.md` 与 `reports/artifacts/` 下可复查 JSON/校验和。

## 目录结构

- `configs/`：`insole_ab_policy.json`（分流与熔断策略阈值）、`insole_ab_seed.json`（初始互斥层与实验组配置）、`antidisturb_policy.json`（门店抗扰检测/边界网格参数）、`antidisturb_budget.json`（高峰吞吐/尾延迟/内存预算）、`antidisturb_peak_seed.json`（满桶覆盖的高峰评测种子）
- `sample_data/`：正常步态分流样本、磨脚异常退化样本、护栏离线回放评测集
- `src/orthotic_insole_ab/`：8 个独立领域子包、`store_antidisturb/`（门店抗扰监控与报告编排）、`insole_db.py` 存储层、`pipeline.py` 编排器、`cli.py` 与 `server.py`
- `tests/`：分模块单元测试与端到端集成测试（含 `test_store_antidisturb.py` 隔离不变式、零方差重放与边界裁定）
- `docs/`：`DESIGN.md`（工程设计文档）与 `SPEC.md`（数学规格与接口契约）
- `reports/`：`antidisturb_monitoring_report.md` 抗扰监控报告与 `artifacts/`（场景输入、结构化结果、处置凭证、性能实测、重放核对、SHA256SUMS）

## 快速运行

```bash
# 运行全部单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行正常步态分流与评估演示
PYTHONPATH=src python3 -m orthotic_insole_ab.cli demo

# 运行磨脚退改飙升自动熔断演示
PYTHONPATH=src python3 -m orthotic_insole_ab.cli degraded

# 任意门店步态批次走现有评估入口（输出完整 evaluate_batch 结果）
PYTHONPATH=src python3 -m orthotic_insole_ab.cli run --input sample_data/gait_sessions_normal.json

# 备赛高峰性能预算基准（默认 4000 会话/批、15 轮；写 reports/artifacts/perf_result.json）
PYTHONPATH=src python3 -m orthotic_insole_ab.cli bench --out reports

# 生成门店抗扰监控报告（三对抗场景 + 性能门限 + 处置依据）到 reports/
PYTHONPATH=src python3 -m orthotic_insole_ab.cli fault-replay --out reports

# 不重算性能，只做确定性重放核对（重算三场景摘要并比对已提交产物与校验和）
PYTHONPATH=src python3 -m orthotic_insole_ab.cli fault-replay --replay --out reports

# 启动标准库 HTTP API 服务（默认端口 8000，compose 映射 23321:8000）
PYTHONPATH=src python3 -m orthotic_insole_ab.server --host 0.0.0.0 --port 8000
```

抗扰监控报告成品：[`reports/antidisturb_monitoring_report.md`](reports/antidisturb_monitoring_report.md)（含门限总表、性能实测、门店隔离指纹、零方差收敛、边界网格裁定与复放命令）。

## HTTP API 端点

- `GET /healthz`：服务健康检查与当前生效版本/熔断状态
- `GET /routes`：可用端点清单
- `GET /api/experiments`：查询当前实验配置与生效版本
- `POST /api/route`：执行步态请求互斥分流、仲裁与磨脚风险评估
- `POST /api/evaluate`：执行批次 SRM 探测、Welch 提升度与磨脚退改熔断裁决
- `POST /api/experiments/publish`：基于乐观锁版本号发布新实验版本并刷新下游缓存
- `GET /api/ledger/verify`：校验哈希链账本完整性并支持原子导出
