# Chagent 系统架构

本文档以当前仓库代码（截至提交 `fb4369f` 及当前工作区校准）为唯一事实来源，描述 Chagent 的真实系统架构、核心数据流、安全边界及阶段性实现状态。

---

## 1. 系统总览

Chagent 是单进程异步 Python Web/CLI 应用，采用 **宿主直读 + 每工作区 Docker 容器执行 + PostgreSQL 全链路持久化** 架构：

```mermaid
flowchart TB
    Client["Web 工作台 (:8765) / 评测平台 (:8766) / CLI"] --> Auth["本机账户认证与租户路由\n(web/accounts.py, web/tenants.py)"]
    Auth --> Runtime["租户 WebRuntime (chagent_user_<uid>)\n正式 Web 入口统一经账户运行时"]
    Runtime --> Runner["AgentRunner 主循环\n(agent/runner.py, 默认 max_turns=48)"]

    subgraph Core["Agent 核心内核"]
        Runner --> Context["ContextBuilder & ContextManager\n(固定前缀、投影缓存、投机/后置压缩)"]
        Runner --> Models["ModelClient (OpenAI / Anthropic)\n(Prompt Caching + outbound 路径保护)"]
        Runner --> Scheduler["ToolScheduler & Gates\n(并发读 / 串行写 + HumanGate / WriteGate)"]
    end

    subgraph Exec["执行层（宿主直读 + 容器执行）"]
        Scheduler --> HostFS["宿主机文件与搜索工具\n(WorkspaceFS, FileVersionTracker, post_write_check)"]
        Scheduler --> Sandbox["Docker Sandbox (每工作区容器)\n(run 级就绪缓存 + ContainerDaemonClient)"]
        Sandbox --> Daemon["容器内常驻 command_daemon.py\n(JSON-lines 多路复用 + subreaper 清理)"]
        Sandbox -. "仅启动/握手失败回退" .-> Worker["一次性 command_worker.py\n(docker exec 监督器)"]
        Scheduler --> Site["site 工具 (action=start/status/probe/logs/stop)\n直接经 docker exec --detach 管理站点"]
    end

    Runner --> PG[("PostgreSQL (psycopg 异步池)\n迁移 0001-0030 / 按账户独立 schema")]
```

---

## 2. 核心请求与执行数据流

一次用户请求在 `AgentRunner.run()`（`src/chagent/agent/runner.py`）中的实际生命周期如下：

1. **开局与状态加载**：回收过期租约（`reap_expired`）→ 开启 run 与心跳任务（每 5s 续约）→ 校验工作区 inode 身份 → 记录 `workspace_manifest_before` → 在宿主主控模式下启动 `NetworkAudit` → 加载历史消息（自动省略跨 run 的旧用户技能结果）、`task_state`、最新 `session_summary` 与 `recovery_note`。
2. **显式记忆短路**：若输入为 `/remember` 命令，由 `MemoryService` 零模型调用直接落库并结束 run（`end_reason="explicit_memory"`）。
3. **主推理循环（默认上限 `max_turns=48`）**：
   - **构建上下文（`_prepare_turn`）**：刷新工具声明 → `ContextManager.prepare()` 投影历史、按预算选轮、必要时触发同步/投机压缩 → `MemoryService.enrich()` 注入长期记忆 → 第 2 轮起在末尾追加非持久化的 `turn_note`（携带 `WorkPlan.next_step`）。
   - **调用模型（`_model_turn`）**：记录 `model_calls` → 绑定 `workspace` / `run_id` / `session_id` → 经 `models/outbound.py` 将宿主真实路径投影为虚拟 `/workspace` 并拦截源码/敏感路径泄露 → 流式消费 `text_delta` 并通过 `TextStreamWriter` 批量写事件 → 完整响应写入 `model_calls.response`（JSONB）并更新实际 `ObservedUsage`。
   - **校验与调度工具**：`validated_calls()` 校验整条回复 → 将工具参数中的虚拟 `/workspace` 还原为宿主路径 → `ToolScheduler.execute_batch()` 执行门禁检查（写工具按轮次聚合为单张审批卡）、按 `execution_mode` 分组并发执行只读工具、串行执行写/命令工具，逐项持久化 `tool_calls`（`status` / `result` JSONB）与 `ToolResultMessage`。
   - **写后静态检查（`src/chagent/tools/post_write_check.py`）**：`write_file` / `edit_file` / `apply_patch` 落盘后自动触发，仅作**非阻断式诊断反馈**（不阻止也不回滚磁盘写入，亦不替代项目单测）：
     - 支持后缀：`.py`、`.json`、`.toml`、`.yaml`、`.yml`；
     - 单文件大小上限：`1 MiB`（`MAX_CHECK_BYTES = 1_048_576`），超限跳过；
     - 软时间预算：单次调用默认 `300ms`（`DEFAULT_TIMEOUT_MS = 300`）由同批文件共享，超时即跳过剩余项，最多返回 `10` 条问题（`MAX_ISSUES = 10`）；
     - `.py` 文件先跑 `ast.parse`，若本机存在可选 `ruff` 且剩余预算 `>= 30ms` 再运行 `ruff check --select E9,F63,F7,F82`；`ruff` 不可用或超时时静默跳过，仍返回 `ast.parse` 结果。
   - **状态观测**：`WorkPlan.observe()` 根据工具结果与 `run_tests` 退出码/计数更新 `next_step`。
4. **收尾与后台任务**：停止网络审计 → 记录 `workspace_manifest_after` 与文件差异 → 事务提交终态并入队异步记忆提取任务 → 回收本 run 的长进程与容器临时目录（`/tmp/chagent-run-<run_id>`）→ 正常 `model_stop` 时按策略调度 `post_turn` 后台压缩。

---

## 3. 执行边界与多账户隔离

详细契约见 [docs/execution/host-controller.md](execution/host-controller.md)。核心事实：

- **三轴执行模型（`src/chagent/execution.py`）**：`boundary` / `capability` / `gate` 由配置开关推导；仅 `boundary=container` + `capability=full` 允许执行命令。
- **全部正式 Web 入口均经多账户运行时（`web/app.py:193`, `web/tenants.py:70-72`）**：固定 `_native_allowed=False` 与 `_workspace_guard`，禁用宿主原生命令且限定访问当前账户 `data/<uid>/workspace/`；各账户使用独立 PostgreSQL schema（`chagent_user_<uid>`）。
- **容器执行分离**：普通命令与测试经 `Sandbox.run_in_daemon()` 复用容器内常驻 `command_daemon.py`（仅启动/握手失败回退 `command_worker.py`；命令启动后断开绝不静默重跑，清理未知进入 `cleanup_pending`）；网站管理由单一工具 `site`（`action=start|status|probe|logs|stop`）通过 `docker exec --detach` 独立路径执行。

---

## 4. 当前实现与验证状态矩阵

严格区分四级状态（定义见 [docs/TESTING.md](TESTING.md#5-验收状态定义)），**跳过的 DB/Docker 用例绝不计入已通过**：

| 能力 / 阶段 | 实现依据（源码） | 功能实现 | 专项 / 离线回归证据 | 真实模型 / 容器验证 |
| :--- | :--- | :--- | :--- | :--- |
| **核心 Agent 循环、上下文、记忆、多账户 Web** | `agent/`, `context/`, `memory/`, `web/`, `storage/`（迁移 `0001`–`0030`） | 已实现 | 提交 `a2bece8` L1 离线回归 `1604` 项（通过 `1160`、跳过 `444`、失败 `0`） | 历史版本有建站与多账户记录（`4024f67` 前）；P0/M1 后**待复验** |
| **P0-1 Prompt Caching** | `models/transcript.py`, `models/openai_chat.py`, `diagnostics/cache.py` | 已实现（`a2bece8`） | `test_model_adapters.py` + `test_prompt_cache.py` 离线通过（25 项） | **待真实供应商实测命中率** |
| **P0-2A/B 容器去重 + 常驻 `command_daemon`** | `tools/sandbox.py`, `hostexec/command_daemon.py`, `daemon_client.py`, `tools/command.py`, `tests_runner.py` | 已实现（`a2bece8`） | `test_command_daemon.py` + 容器生命周期等 38 项离线通过 | 本地子进程微基准已测；**真实 Docker 容器端到端待测** |
| **P0-3 本地搜索与热路径加速** | `tools/search.py`, `tools/filesystem.py`, `tools/context.py`, `tools/edit_diff.py` | 已实现（`a2bece8`） | `test_search_tools.py` + `test_filesystem_tools.py` + `test_edit_tool.py` 通过（36 项） | 离线微基准已测 |
| **M1 质量地基**（`FileVersionTracker`、写后静态检查、`run_tests`/`process` 常驻声明、120s 超时、`max_turns=48`、测试堆栈提炼） | `tools/context.py`, `post_write_check.py`, `filesystem.py`, `patch.py`, `builtin.py`, `command.py`, `tests_runner.py`, `agent/runner.py`, `config/__init__.py` | 已实现（`fb4369f` + 工作区重命名同步） | `test_m1_quality_foundation.py` + `test_deferred_tools.py`（见本轮自检结果） | **待真实模型对比验收** |
| **自主评测平台（P0–P4, E1–E4）与 Terminal-Bench（TB0–TB2.3）** | `eval/` | 已实现（P5 未实现） | 离线单测通过；TB2.2 零付费控制为历史验收（`4024f67`） | TB2.3 **未验收**；`core-v2` 历史 `incomplete`；P0/M1 后**待重跑基线** |
| **M2 编码质量与验收** | `agent/work_plan.py`、`runner.py`、`context/compactor.py`、`context/repo_map.py`、`agent/diff_critic.py` | 已实现，独立审查默认关闭 | [本地专项](TESTING.md#m2-编码质量与验收专项) | 待真实模型对照 |
| **M3 执行效率与并发控制**（流式预执行、端到端路径级写锁与批量 DB 提交、增量/异步工作区清单、容器内 run 级后台进程与异常恢复） | `tools/scheduler.py`、`tools/workspace.py`、`files.py`、`tools/filesystem.py`、`storage/runs.py`、`workspace_manifest.py`、`agent/runner.py`、`hostexec/command_daemon.py`、`hostexec/command_worker.py`、`daemon_client.py`、`tools/sandbox.py`、`tools/command.py`、`tools/processes.py` | 已实现（各开关均支持环境变量回退） | L1 离线 + L2 隔离 PostgreSQL + L3 真实 Docker（`chagent:local`）工程验收全部通过（269 项 M3 专项 + 53 项 L3 零失败零跳过） | **真实模型 A/B 已执行（48 runs，`deepseek-flash`），端到端 P50 降幅 17.6%–22.7% 未达 40% 规划目标（详见 `eval/results/m3-final-acceptance-20261224/REPORT.md`）** |
| **M4 规划能力** | 未实现（按数据触发） | 待开发 | — | — |

---

## 5. 已知工程约束与源码文字差异

1. **宿主主控档 `exec_command` 后台进程**：默认通过常驻 `command_daemon.py` 支持 run 级临时后台进程（`yield_time_ms` + `process(list/read/stop)`，`Sandbox.release()` 强制清理并确认退出；关闭 `CHAGENT_CONTAINER_BG_PROCESSES=false` 可回退至禁用）。持久站点仍需调用 `site`（`action="start"`）。
2. **图片与扫描件未接入模型视觉**：暂不支持 OCR 或 `view_image`。
3. **写操作路径级并发锁**：非宿主文件写工具（`write_file`/`edit_file`/`apply_patch`）默认按规范化路径字典序加锁并发执行，同路径按 `call_index` 顺序串行，命令工具仍持全工作区独占锁（可通过 `CHAGENT_PATH_WRITE_LOCKS=false` 回退全工作区串行）。
4. **工作区清单增量与异步化**：`before` 清单与首轮状态加载并行；纯只读/问答 run 跳过二次全树扫描，文件写 run 增量更新 `ManifestCache`，命令 run 仍执行完整扫描（可通过 `CHAGENT_INCREMENTAL_MANIFEST=false` 回退同步全量扫描）。
