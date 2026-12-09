# 本地运行

当前项目为 Python 3.11 纯标准库工程（零第三方依赖），当前执行环境不提供 Docker，无需创建 `.venv`，也不要运行 `pip` / `uv install` 或 `docker compose`。

直接运行测试（0 秒启动）：

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

若当前环境已预装 `pytest`，也可直接运行：

```sh
PYTHONPATH=src python3 -m pytest -q
```

请优先使用仓库自带的 CLI 子命令（如 `demo`/`degraded`/`run`、`bench`、`fault-replay`）进行终端探测、压测与对抗验证；启动服务时直接沿用 README 里的本地命令，去掉 `docker compose exec -T app`。

门店抗扰监控报告的标准复查流程（纯标准库，约 15 秒）：

```sh
# 生成 reports/antidisturb_monitoring_report.md 与 reports/artifacts/ 全部证据
PYTHONPATH=src python3 -m orthotic_insole_ab.cli fault-replay --out reports

# 只重算确定性场景摘要并与已提交产物比对（不跑性能计时）
PYTHONPATH=src python3 -m orthotic_insole_ab.cli fault-replay --replay --out reports

# 单独跑高峰性能预算（p99 尾延迟 / RSS 峰值 / 吞吐下限 / 现值基线比对）
PYTHONPATH=src python3 -m orthotic_insole_ab.cli bench --out reports
```

`fault-replay` 与 `bench` 的硬门限全部通过时进程退出码为 0，否则为 1；场景种子固定为 `20261208`，同输入重放的 `replay_digest` 必须一致。
