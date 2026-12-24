# 开发指南

本文档面向参与 Chagent 开发的工程师与 AI Agent，说明本地安装机制、源码模块职责、常见扩展方式及必须遵守的工程约束。

---

## 1. 开发环境与安装机制

```sh
uv sync                         # 安装核心依赖并以 editable 模式安装 chagent
uv sync --extra documents       # 可选：PDF / Word / Excel 解析依赖
cp -n .env.example .env         # 准备本地环境变量（不提交 Git）
```

### 关于 editable 安装与 `PYTHONPATH=src`

- `uv.lock` 与 `.venv` 元数据默认以 **editable 模式**（`source = { editable = "." }`）安装 `chagent`，普通终端直接使用 `.venv/bin/python` 或 `uv run` 通常可直接导入 `chagent`。
- **何时必须显式指定 `PYTHONPATH=src`**：
  1. 当宿主环境注入了外部 `sitecustomize`、代理 shim 或自定义隔离启动器导致 `.pth` 失效时（`scripts/start.command` 与 `scripts/start-host-controller.command` 为此统一显式导出 `PYTHONPATH=src`）；
  2. 使用系统 `python3` 而非 `.venv/bin/python` 时；
  3. 需要同时导入仓库根目录模块（如 `eval/` 或 `scripts/`）时（使用 `PYTHONPATH=src:.`）。
- **命令前缀注意**：若使用 `uv run`，环境变量必须写在 `uv run` **之前**（例如 `PYTHONPATH=src uv run --env-file .env python ...`），不能写在 `uv run` 参数之后。

---

## 2. 源码模块地图（`src/chagent/`）

| 目录 / 文件 | 核心职责 |
| :--- | :--- |
| `agent/runner.py` | `AgentRunner` 主循环（默认 `max_turns=48`）、心跳租约、预算暂停/恢复、清单与网络审计钩子 |
| `agent/work_plan.py`, `turn_note.py`, `budget.py` | 轮次进度提示、基于工具结果的工作计划、可暂停时间预算 |
| `context/builder.py`, `manager.py`, `compactor.py`, `projection.py`, `selection.py` | 固定系统前缀组装、投影缓存、按预算选轮、投机/后置压缩 |
| `models/openai_chat.py`, `anthropic.py`, `transcript.py`, `outbound.py`, `settings.py` | 供应商流式解码、Prompt Caching 断点、出口路径保护、预设与环境变量解析 |
| `tools/builtin.py`, `registry.py`, `scheduler.py`, `executor.py`, `gate.py`, `policy.py` | 工具注册、延迟加载索引、并发/串行批调度、`HumanGate`/`WriteGate` 门禁 |
| `tools/filesystem.py`, `edit_diff.py`, `patch.py`, `post_write_check.py`, `search.py`, `workspace.py` | 宿主机安全文件读写、服务端自动乐观锁（`FileVersionTracker`）、写后静态检查、正则搜索 |
| `tools/command.py`, `tests_runner.py`, `processes.py`, `sandbox.py`, `site.py` | 命令与测试执行、长进程管理、Docker 工作区容器生命周期、建站服务（`site`） |
| `hostexec/command_daemon.py`, `daemon_client.py`, `command_worker.py`, `task_environment.py`, `native.py` | 容器常驻守护进程、宿主机长连接客户端、一次性监督器、评测独立任务环境、单租户原生执行 |
| `storage/database.py`, `migrate.py`, `runs.py`, `repositories.py`, `migrations/` | `psycopg` 异步连接池、SQL 校验和迁移（`0001`–`0030`）、事件缓冲与事务仓库 |
| `memory/`, `sessions/`, `skills/`, `user_skills.py`, `users/` | 长期记忆与异步提取、会话管理、8 个内置技能、用户技能导入、本机多账户存储 |
| `web/app.py`, `tenants.py`, `runtime.py`, `*_api.py`, `static/` | FastAPI 路由、多账户懒加载租户运行时、白名单静态资源与原生 JS 前端 |

---

## 3. 常见扩展方式

### 新增内置工具
1. 继承 `AgentTool`（`src/chagent/tools/base.py`），明确声明：
   - `execution_mode`（只读无副作用设 `"parallel"`，其余保持 `"sequential"`）
   - `mutates_workspace`、`requires_workspace`、`requires_host_execution`
   - 严格的 JSON Schema（`additionalProperties: False`）
2. 在 `src/chagent/tools/builtin.py` 的 `create_builtin_registry()` 中按能力开关注册；若属低频大 schema 工具，可评估加入 `DEFERRABLE_TOOLS`（高频核心工具如文件读写、搜索、`exec_command`、`run_tests`、`process` 不得延迟）。
3. 编写对应单元测试，覆盖正常路径、参数校验、路径越界与错误返回。

### 新增数据库迁移
1. 在 `src/chagent/storage/migrations/` 下按顺序添加下一个编号（当前最新为 `0030_container_cleanup.sql`，下一编号为 `0031_*.sql`）。
2. **严禁修改已应用的迁移文件**：`migrate.py` 校验每份 SQL 的 SHA-256，篡改历史文件会直接拒绝启动。
3. 同步更新 [docs/configuration/database.md](configuration/database.md) 的迁移清单。

### 新增前端静态模块
- `src/chagent/web/app.py` 的 `ASSETS` 字典是静态文件的显式白名单，新增 `.js` / `.css` / `.html` 必须在此登记，否则返回 404（并被 `tests/test_web_ui.py` 校验）。

---

## 4. 不可破坏的工程约束

1. **Prompt Cache 前缀稳定**：`BasicContextBuilder` 的系统消息各段（`SECTION_ORDER`）必须在单次 run 内保持字节一致；任何每轮变化的信息（如 `turn_note`）只能放在消息尾部，且不得破坏 Anthropic 的历史 `cache_control` 断点。
2. **出口路径与密钥隔离**：
   - 发往模型供应商的请求必须经 `models/outbound.py` 投影虚拟 `/workspace`，拒绝泄露工作区真实宿主路径或 Chagent 源码路径。
   - 容器子进程环境不得继承模型 API Key 或 `CHAGENT_DATABASE_URL`。
3. **禁止静默重跑已启动的副作用命令**：一旦命令在容器或宿主中启动，若连接断开或超时，必须标记 `outcome_unknown` 或 `cleanup_pending`，不得自动重试执行。
4. **多账户隔离边界**：任何容器、文件或会话操作必须经过当前租户的 `_workspace_guard` 与独立 schema（`chagent_user_<uid>`），禁止跨账户枚举或清理资源。
5. **程序源码目录保护**：`boundaries.validate_workspace()` 禁止将 Chagent 自身源码目录、子目录或包含程序的父目录作为用户工作区；测试须使用 `TemporaryDirectory`。
6. **避免热路径同步重操作**：不要在每次命令或文件读取中引入无缓存的 `docker inspect`、全盘扫描或冗余 SQL 查询。
