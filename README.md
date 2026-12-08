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

## 目录结构

- `configs/`：`insole_ab_policy.json`（分流与熔断策略阈值）、`insole_ab_seed.json`（初始互斥层与实验组配置）
- `sample_data/`：正常步态分流样本、磨脚异常退化样本、护栏离线回放评测集
- `src/orthotic_insole_ab/`：8 个独立领域子包、`insole_db.py` 存储层、`pipeline.py` 编排器、`cli.py` 与 `server.py`
- `tests/`：分模块单元测试与端到端集成测试
- `docs/`：`DESIGN.md`（工程设计文档）与 `SPEC.md`（数学规格与接口契约）

## 快速运行

```bash
# 运行全部单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行正常步态分流与评估演示
PYTHONPATH=src python3 -m orthotic_insole_ab.cli demo

# 运行磨脚退改飙升自动熔断演示
PYTHONPATH=src python3 -m orthotic_insole_ab.cli degraded

# 启动标准库 HTTP API 服务（默认端口 8000，compose 映射 23321:8000）
PYTHONPATH=src python3 -m orthotic_insole_ab.server --host 0.0.0.0 --port 8000
```

## HTTP API 端点

- `GET /healthz`：服务健康检查与当前生效版本/熔断状态
- `GET /routes`：可用端点清单
- `GET /api/experiments`：查询当前实验配置与生效版本
- `POST /api/route`：执行步态请求互斥分流、仲裁与磨脚风险评估
- `POST /api/evaluate`：执行批次 SRM 探测、Welch 提升度与磨脚退改熔断裁决
- `POST /api/experiments/publish`：基于乐观锁版本号发布新实验版本并刷新下游缓存
- `GET /api/ledger/verify`：校验哈希链账本完整性并支持原子导出
