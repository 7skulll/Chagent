# Chagent 架构与演进蓝图

本文档是 Chagent 的单一架构真源，说明当前系统结构、安全边界选型、已完成的性能优化（P0），以及下一阶段以**小体量实现极高编码质量与输出效率**的演进路线（M1–M4）。

---

## 1. 设计原则

1. **小体量、高杠杆**：核心引擎保持轻量 Python 代码库，拒绝重资产膨胀（不做多平台自研内核沙箱、不做语音/插件市场、不往热路径堆冗余同步审计）。
2. **宿主直读 + Docker 执行的黄金分工**：
   - **宿主机侧**：文件读写、代码搜索、AST Repo Map、写后毫秒级静态检查直接访问 bind 挂载的工作区目录，绕开 macOS Docker virtiofs 的小文件 I/O 瓶颈。
   - **容器侧**：一切命令执行、依赖安装、编译构建、测试运行与建站服务都在每工作区独立 Docker 容器内执行，提供统一工具链（Python / Java / Node）与隔离边界。
3. **默认快路径 + 确定性质量闭环**：把模型往返次数压到最少（开局看清全仓、写后 0 轮反馈、边流边执行），在交付前用确定性门禁与独立审查员守住质量底线。
4. **数据驱动迭代**：所有核心策略改动均可通过内置 `eval/` 平台与固定基准量化验证，只保留实测提速或提质的改动。

---

## 2. 当前系统架构

```mermaid
flowchart TB
    User["Web 工作台 / CLI / Eval 平台"] --> WebAPI["FastAPI Web & Auth 层 (多账户隔离)"]
    WebAPI --> Runner["AgentRunner 主循环 (src/chagent/agent/runner.py)"]

    subgraph Core["Agent 核心内核"]
        Runner --> Context["ContextBuilder / ContextManager\n(固定前缀、投影缓存、投机/后置压缩)"]
        Runner --> Models["ModelClient (OpenAI / Anthropic)\n(Prompt Caching 断点 + 出口路径保护)"]
        Runner --> Scheduler["ToolScheduler & Gates\n(并发批调度 + HumanGate / WriteGate)"]
    end

    subgraph Execution["黄金分工执行层"]
        Scheduler --> HostFS["宿主机直读/写/搜索\n(WorkspaceFS / GrepTool / edit_diff)"]
        Scheduler --> Sandbox["Docker Sandbox (每工作区容器)\n(run 级就绪缓存 + ContainerDaemonClient)"]
        Sandbox --> Daemon["容器内常驻 command_daemon.py\n(JSON-lines 多路复用 + subreaper 进程树清理)"]
    end

    Runner --> PG[("PostgreSQL\n(会话/消息/事件/记忆/审批/租户 schema)")]
```

### 核心模块职责

| 模块 | 路径 | 职责 |
| :--- | :--- | :--- |
| Agent 循环 | `src/chagent/agent/` | 驱动多轮推理与工具调度、运行预算、流式输出、工作计划 |
| 上下文引擎 | `src/chagent/context/` | 预算控制、虚拟 `/workspace` 路径投影、增量摘要与压缩 |
| 模型适配层 | `src/chagent/models/` | OpenAI / Anthropic 流式协议、Prompt Caching、敏感路径拦截 |
| 工具与审批 | `src/chagent/tools/` | 文件/补丁/搜索/命令/测试/建站/网页/技能工具，以及门禁调度 |
| 容器执行层 | `src/chagent/hostexec/` | `command_daemon.py` 常驻守护进程、`daemon_client.py`、独立任务环境 |
| 存储与租户 | `src/chagent/storage/`, `users/` | PostgreSQL 连接池、迁移（至 `0030`）、事件批写、多账户隔离 |
| 评测平台 | `eval/` | 两臂对照实验、冻结容器 trial、内部小集校准、Terminal-Bench 桥接 |

---

## 3. 安全边界设计（Docker 方案）

Chagent 明确采用 **每工作区 Docker 容器** 作为命令执行边界：
- **隔离内容**：命令进程、依赖缓存（`/cache` 独立卷）、临时目录（`/tmp/chagent-run-<run_id>`）、出网观测与端口仅绑定 `127.0.0.1`。模型 API Key 与数据库连接串绝不传入容器。
- **生命周期**：打开工作区即预热容器；空闲超时自动回收；异常未确认清理时标记 `cleanup_pending` 阻止复用，支持显式重建。
- **性能保障（P0-2）**：
  - 同一 run 内复用容器就绪状态，消除重复 `docker inspect` / `image_stale`；
  - 容器内运行单线程 `selectors` 常驻进程 `command_daemon.py`，通过一条长连接 `docker exec -i` 多路复用所有命令与流式输出，单命令框架开销压至 **~6ms**；
  - 若守护进程启动失败，自动无缝回退到 one-shot `command_worker.py`；若命令已启动后异常断开，绝不静默重跑，直接走 `finish_invocation` 清理确认。

---

## 4. 已完成里程碑：P0 性能地基（2026-12-24）

| 优化项 | 关键实现 | 实测效果 |
| :--- | :--- | :--- |
| **P0-1 Prompt Caching** | Anthropic 3 处 `cache_control` 断点（跳过末尾 `turn_note`）；OpenAI `prompt_cache_key`；缓存审计兼容 | 消除长任务前缀全量重算，显著降低 TTFT 与输入成本 |
| **P0-2A 容器热路径去重** | `image_stale` 30s TTL + `RepoDigests` 缓存 + run 级容器缓存 + 正常退出免 `docker exec stop` | 同 run 连续 5 次命令 Docker CLI 调用从 ~30 次降至 ~6 次 |
| **P0-2B 常驻容器守护进程** | `command_daemon.py` + `ContainerDaemonClient` 长连接复用与进程组清理 | 单命令热调度 **6.37ms**（较冷启动提速 4.1x，计入 Docker CLI 提速 ~25–40x） |
| **P0-3 本地热路径提速** | `GrepTool` 字节/正则预筛；`ToolContext` 透传 `workspace_id` 去冗余 PG 查询；`edit_diff` 上界剪枝 | 400 文件搜索耗时下降 >30%；`read_file` 零多余 DB 查询 |

---

## 5. 下一阶段演进路线（M1–M4）

目标：以 **<2,000 行净增量代码**，在编码质量与端到端输出效率上全面超越常规单通 Agent。

### M1：质量地基（约 400 行）
- **服务端自动版本乐观锁**：Harness 按 `(run, path)` 自动记录 `read_file` 读到的 SHA-256，取消让模型手抄 64 位 `expected_sha256`，根除哈希抄错导致的编辑失败。
- **写后 0 轮静态反馈**：`edit_file` / `write_file` / `apply_patch` 落盘后自动在宿主机执行极速语法/格式检查（Python `ast.parse` / `ruff`、JSON/YAML 等，限时 300ms），直接把报错行号附在工具结果中返回。
- **工具面与预算校准**：将 `run_tests` / `process` 移出 `DEFERRABLE_TOOLS`；放宽 `exec_command` 超时上限（支持 120s）与默认 `max_turns`；优化测试输出的失败堆栈提取。

### M2：高信噪比上下文与强制验收闭环（约 750 行）
- **AST Repo Map + `AGENTS.md` 自动注入**：run 启动时生成紧凑的工作区符号地图（目录骨架 + 类/函数签名 + 测试入口），把常规 3–5 轮盲摸探索压成 0–1 轮。
- **工作集驱动压缩**：重构 `compactor.py`，维护 Live Working Set（原始需求、已改文件 diff、最新失败测试完整 traceback），压缩只折叠旧探索输出，工作集 100% 高保真保留。
- **双层 Verifier Gate（核心质量护城河）**：
  1. **确定性收尾门禁**：基于具体文件名与失败用例事实（取代泛泛口号型 `WorkPlan`），若改了代码未验证或仍有失败检查则拦截 `stop`。
  2. **独立干净上下文 Diff Critic**：非平凡改动交付前，由独立快模型对照“原始需求 + `git diff` + 测试结果”做一次挑刺审查，发现漏项或 bug 直接退回修复。

### M3：极限吞吐执行内核（约 450 行）
- **Streaming Tool Prefetch**：在流式消费 `ToolCallEndEvent` 时，对只读 `parallel` 工具立即后台预执行，消除等待 `DoneEvent` 的流式尾延迟。
- **文件级并发写锁 + 批量 DB 提交**：不同文件的写操作并发执行；工具结果落库合并为批次事务；`workspace_manifest` 改增量/异步，不阻塞主链路。
- **容器内后台进程支持**：通过 `command_daemon` 放开容器内临时后台服务调试能力。

### M4：极简多代理与动态路由（约 400 行）
- **快/慢模型双档路由**：探索、压缩、Diff Critic 走极速快模型，核心编码与排错走主力强模型。
- **单原语 `spawn_subagent`**：仅支持 `explorer`（并行只读探索）与 `verifier`（独立验收）两种轻量角色。
- **Mid-turn Steering**：运行中支持用户输入插队，在当前工具批完成后直接注入下一轮纠偏。
