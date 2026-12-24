# Terminal-Bench / Harbor 评测接入

本文档记录 Chagent 接入 Harbor / Terminal-Bench 评测体系的架构、历史验证记录（TB0–TB2.2）与当前未收口项（TB2.3）。

---

## 1. 接入架构与固定版本

源码目录：`eval/benchmarks/terminal_bench/`

- **固定外部基线**：Harbor `0.25.0`、Terminal-Bench `4.1.0`（66 题）。
- **桥接模块**：`harbor_agent.py` 实现 Harbor `BaseAgent` 桥接；`tb2.py`、`tb22.py`、`tb23.py` 与 `live_policy.py` 负责发布包/镜像冻结、槽位认领与逐请求预算控制；离线单测位于 `tests/test_tb2.py`、`tests/test_tb22.py`、`tests/test_tb23.py`。
- **独立验证口径**：必须由官方发布镜像与官方 verifier 产出原始 `reward`（`1.0` / `0.0`），不以自写脚本替代官方判分。

---

## 2. 状态记录（区分历史参考与当前基线）

> **口径说明**：TB0–TB2.3 的历史运行均发生在 **P0 / M1 之前**（对应提交 `5180ded` 与 `4024f67`），原始诊断 JSON 快照保留在对应 Git 历史提交中。在当前代码（含 P0 + M1）下尚未重新执行 Docker / 真实模型复验，以下旧结论仅作为**历史参考**。

| 阶段 | 历史状态（对应提交） | 历史证据摘要 | 当前代码（`fb4369f` 后）状态 |
| :--- | :--- | :--- | :--- |
| **TB0（环境与题集冻结）** | 历史完成（`8b46887`） | Harbor 0.25.0 + Terminal-Bench 4.1.0，66/66 题可解析 | 外部版本未变 |
| **TB1（官方镜像对照）** | 历史完成（`8b46887`） | `music-harmony` 与 `freight-dispatch-shift` 官方 oracle/nop 对照，`reward` 为 `1.0` / `0.0` | 外部镜像基线参考 |
| **TB2.1（桥接与单槽冒烟）** | 历史完成（`5180ded`） | Harbor 外部 Agent 桥接与单槽 Docker 冒烟 | 待当前代码复验 |
| **TB2.2（零付费控制验收）** | 历史已验收（`4024f67`） | 5 个零付费控制槽（正控 1.0、缺失 0.0、服务探针 0.0、超时与取消未判分；9 容器 8 网络无残留） | 待当前代码复验 |
| **TB2.3（真实付费单题诊断）** | **历史已执行、未验收**（`4024f67`；补修见 `a2bece8`） | 历史单槽（`deepseek-flash`，$0.0042975）在 5 次工具额度处中止，官方 verifier 未启动、原始判分为空 | **待复跑收口** |

---

## 3. 离线校验与待决事项

离线桥接单测（无需 Docker 与真实模型）：

```sh
env -u NODE_OPTIONS PYTHONPATH=src:. \
  .venv/bin/python -m unittest eval/benchmarks/terminal_bench/tests/test_tb23.py -q
```

**待决事项**：
- 在 M1 已将默认 `max_turns` 提升至 `48`、命令超时上限提升至 `120s` 后，需确认 TB2.3 真实单题槽的工具额度与预算上限，在当前代码下完成一次可产出官方 verifier 原始 `reward` 的复跑以正式收口 TB2.3。
