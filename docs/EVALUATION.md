# 自主评测体系（`eval/`）

本文档说明 Chagent 内置自主评测平台的架构、数据库连接优先级、实验协议、容器独立判分机制与当前状态。

---

## 1. 定位、入口与数据库连接

`eval/` 是内置在仓库中的独立评测子系统，用于对 Chagent 的提示词、上下文策略、工具面和执行内核做**可复现、可归因、带费用硬门禁**的对照实验。

| 入口 | 命令 / 地址 | 用途 |
| :--- | :--- | :--- |
| **评测 Web 平台** | `./scripts/start-eval-platform.command`（默认 `http://127.0.0.1:8766`） | 管理员登录后选择用例、配置预算与费率、生成冻结计划、人工确认后启动、查看进度与对照报告 |
| **容器独立任务环境 CLI** | `PYTHONPATH=src:. .venv/bin/python -m eval.cli task-env ...` | 独立快照工作区、多服务依赖、断网只读验证容器 |
| **内部产物小集校准** | `PYTHONPATH=src:. .venv/bin/python -m eval.cli smallset ...` | 版本化三题控制组（正确/错误控制），**仅用于校准评测仪器本身** |
| **固定保留任务两臂回归** | `PYTHONPATH=src:. .venv/bin/python -m eval.regression prepare\|calibrate\|run\|report\|stop` | 四题 × 20 次/臂（共 160 槽）交错对照回归 |
| **Terminal-Bench 桥接** | `eval/benchmarks/terminal_bench/` | 详见 [docs/benchmarks/terminal-bench.md](benchmarks/terminal-bench.md) |

### 评测数据库连接优先级

`eval/platform_worker.py` 解析数据库连接的实际顺序为：

```python
env.get("CHAGENT_EVAL_DATABASE_URL") or env.get("CHAGENT_DATABASE_URL")
```

- 评测平台为管理员创建独立 PostgreSQL schema（`chagent_eval_<uid>`），与主控的 `chagent_user_<uid>` 隔离；结果目录位于账户个人目录 `data/<uid>/evaluations/`。
- 若主控使用 Compose PostgreSQL（`127.0.0.1:5433/chagent`），且希望评测平台共用该实例，需显式配置 `CHAGENT_EVAL_DATABASE_URL` 或 `CHAGENT_DATABASE_URL` 指向该端口。

---

## 2. 核心设计原则与已交付能力

### P0–P4 评测基础线（已实现）
- **只读导出与时间线（P0–P1）**：`eval/records.py`, `eval/spans.py` 从 PostgreSQL 导出结构化运行记录与耗时分片（模型推理、工具执行、审批等待分离）。
- **归因与人工盲评工作表（P2）**：`eval/attribute.py`, `eval/annotations.py`, `eval/review_sheet.py` 支持失败归因与双人盲评工作表生成及回收校验（语义判据与自动提案合并 P5 **未启用**）。
- **三层回放（P3）**：`eval/replay/` 区分确定性工具/上下文离线回放与真实供应商调用。
- **预登记两臂对照协议（P4）**：`eval/prereg.py`, `eval/runner.py`, `eval/report.py`, `eval/budgets.py`：
  - 先冻结用例、代码 commit、提示词/配置与预算上限生成计划，点击“确认启动真实测试”后才调用模型；
  - 槽位一次性执行，交错调度两臂消除时间漂移；
  - `STOP` 信号在槽位边界生效；单次请求若缺失用量导致费用未知，立即触发未知费用停机门禁，不做猜测估算。

### E1–E4 容器测评链路（已实现）
- **独立快照容器与多服务拓扑（B/D 批）**：每个任务使用私有工作区卷与任务专属服务网络，支持按健康检查依赖启动多服务（`src/chagent/hostexec/task_environment.py`, `task_services.py`）。
- **独立断网验证容器（C 批）**：任务容器清理后，将冻结产物送入只读、断网的验证容器独立判分，明确区分业务失败（`fail`）与基础设施错误（`infra_error`）。
- **真实 AgentRunner 接线（E1–E4）**：支持 `command-only` 冻结工具面，通过 `CHAGENT_EVAL_CONTAINER_TASKS` 将可信冻结任务目录接入评测平台 Web 与 worker 执行；`smallset` 内部三题校准链路已接通。

---

## 3. 用例集分类与禁止混算规则

不同性质的用例集必须分开统计，**禁止将校准集与能力评测集混算**：

| 资产 | 路径 | 用途定位 | 当前状态 |
| :--- | :--- | :--- | :--- |
| **`smallset` 内部产物小集** | `eval/smallsets/` | **评测仪器校准**（正确/错误控制组，验证工具/产物/清理链路） | 历史校准已通；**不用于模型能力排名** |
| **宿主确定性用例集** | `eval/cases/` | 工具/技能选择与事实契约回归（23 份用例，本机支持 17 份，沙箱可用时 19 份） | 历史验收已跑；P0/M1 后待复跑 |
| **固定工程任务集 `core-v2`** | `eval/holdouts/core-v2` | 两臂工程能力对照（4 题 × 20 次/臂） | 历史停于 52/160（未知费用停机，`incomplete`）；**当前基线待测** |
| **Terminal-Bench 题集** | `eval/benchmarks/terminal_bench/` | 外部标准化终端工程基准（66 题） | TB2.2 零付费控制通过；TB2.3 真实单题未收口（见 [benchmarks/terminal-bench.md](benchmarks/terminal-bench.md)） |
| **M3 真实模型 A/B 验收集** | `eval/results/m3-final-acceptance-20261224/` | M2 (`23abc25`) vs M3 24 题交错配对（48 runs，`deepseek-flash` + 真实 PG/Docker） | 已执行并可复算；P50 下降 17.6%–22.7%（未达 40% 目标），详见目录内 `REPORT.md` |
| **P5 语义判据与提案门禁** | — | 自动化迭代门禁 | **未实现 / 未启用** |

---

## 4. 使用约束

1. **禁止用历史版本数据冒充当前基线**：P0 与 M1 引入了 Prompt Caching、自动版本锁、写后静态检查与 `max_turns=48`，2026-11 月的历史实验数据仅作历史参考，不能作为当前迭代对照组。
2. **费用门禁不可绕过**：实验必须配置 `eval/budgets.py` 预算上限与明确费率表，遇未知用量或基础设施错误必须单独归类，不计入有效能力分母（详见 [ROADMAP.md](ROADMAP.md#5-量化验收指标体系)）。
