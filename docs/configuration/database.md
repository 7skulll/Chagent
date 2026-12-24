# 数据库与多账户命名空间配置

本文档以 `src/chagent/storage/`、`src/chagent/config/__init__.py`、`src/chagent/web/tenants.py` 与 `src/chagent/users/` 为唯一依据，说明 PostgreSQL 配置、全部 30 项迁移清单及多账户隔离机制。

---

## 1. 连接配置与使用场景

项目使用 `psycopg` 异步连接池与原生 SQL（无 ORM）：

| 环境变量 | 代码默认值 | 说明 |
| :--- | :--- | :--- |
| `CHAGENT_DATABASE_URL` | `postgresql:///chagent` | PostgreSQL 连接串 |
| `CHAGENT_DB_POOL_MIN_SIZE` | `1` | 连接池最小连接数 |
| `CHAGENT_DB_POOL_MAX_SIZE` | `4` | 连接池最大连接数 |
| `CHAGENT_DB_TIMEOUT` | `5.0`（秒） | 获取连接的超时秒数 |
| `CHAGENT_MEMORY_WORKER_CONCURRENCY` | `1` | 异步记忆提取 worker 并发数；非单连接池时至多为 `CHAGENT_DB_POOL_MAX_SIZE - 1` |

### 三类数据库使用场景

1. **Compose PostgreSQL（宿主主控默认）**：
   - `scripts/start-host-controller.command` 先启动 `docker compose up -d db`（映射至 `127.0.0.1:5433`），再通过 `CHAGENT_HOST_DB_COMPOSE=true` 自动将主控连接串拼为 `postgresql://chagent:<CHAGENT_DB_PASSWORD>@127.0.0.1:5433/chagent`。
   - 需要 `.env` 中配置 `CHAGENT_DB_PASSWORD`（以及 `compose.yaml` 解析所需的 `CHAGENT_WORKSPACES`）。
2. **本机 PostgreSQL（离线演示 / 直连测试）**：
   - 使用 `.env` 中的 `CHAGENT_DATABASE_URL`（默认本机 Unix socket `postgresql:///chagent`），首次需执行 `createdb chagent`。
   - 手动检查与迁移命令（环境变量必须放在 `uv run` 之前）：
     ```sh
     PYTHONPATH=src uv run --env-file .env python -m chagent.storage check
     PYTHONPATH=src uv run --env-file .env python -m chagent.storage migrate
     ```
3. **评测平台数据库（`eval/platform_worker.py`）**：
   - 优先级：`CHAGENT_EVAL_DATABASE_URL` > `CHAGENT_DATABASE_URL`。
   - 使用管理员专属 schema `chagent_eval_<uuid>`，与主控 `chagent_user_<uuid>` 分离。

---

## 2. 本机多账户与 Schema 隔离

- **账户凭据库**：存于本机 `CHAGENT_ACCOUNT_DIR/accounts.sqlite3`（默认 `~/Library/Application Support/Chagent/accounts`），目录权限 `0700`、文件 `0600`；密码使用随机盐 `scrypt`，会话 token 仅存 SHA-256 摘要，cookie 为 `HttpOnly` + `SameSite=Strict`。密码与 token 绝不写入 PostgreSQL 或模型上下文。
- **PostgreSQL 命名空间（`src/chagent/web/tenants.py`）**：
  - 首次登录访问主控时，为该账户懒创建独立 schema `chagent_user_<uuid>`（连接参数 `-c search_path=chagent_user_<uuid>`），自动应用全部迁移并分配独立连接池。
  - 评测平台为管理员使用独立 schema `chagent_eval_<uuid>`，与主控数据分离。
  - 账户停用后，后台 `TenantRuntimes.watch()`（2s 周期）自动销毁并回收该租户运行时与连接池。
- **隔离边界声明**：这是应用层路由与数据库命名空间隔离，不替代操作系统级多用户权限隔离；拥有本机 OS、终端或数据库超级用户权限的电脑所有者仍是可信管理者。

---

## 3. 迁移机制与完整清单（共 30 项：`0001`–`0030`）

迁移 SQL 位于 `src/chagent/storage/migrations/`，按文件名排序执行，使用 PostgreSQL 事务锁串行化并校验每份文件的 SHA-256。**严禁修改已应用的迁移文件**；Web 启动与单次运行会自动应用缺失迁移。

| 编号 | 文件名 | 核心表 / 变更内容 |
| :--- | :--- | :--- |
| 0001 | `0001_core.sql` | `workspaces`、`sessions`、`runs`、`messages` |
| 0002 | `0002_execution.sql` | `model_calls`、`tool_calls`、`run_events` |
| 0003 | `0003_sessions.sql` | 会话更新时间、归档时间与 `task_states` |
| 0004 | `0004_context_summaries.sql` | `session_summaries`、`compaction_calls` |
| 0005 | `0005_long_runs.sql` | 摘要来源运行引用与 `tool_artifacts` |
| 0006 | `0006_memories.sql` | `memories`、`memory_revisions`、`memory_extractions` |
| 0007 | `0007_run_end_reasons.sql` | `runs.end_reason` 与状态/原因一致性约束 |
| 0008 | `0008_tool_scheduling.sql` | `tool_calls.call_index` 批次序号 |
| 0009 | `0009_memory_jobs.sql` | `memory_jobs` 异步提取队列 |
| 0010 | `0010_run_ownership.sql` | 运行所有权令牌与租约到期时间 |
| 0011 | `0011_memory_job_claims.sql` | 记忆任务领取令牌，防止过期 worker 覆盖 |
| 0012 | `0012_explicit_memory_end_reason.sql` | 允许 `completed` 终态携带 `explicit_memory` |
| 0013 | `0013_repeated_tool_call_end_reason.sql` | 新增 `repeated_tool_call` 失败终态 |
| 0014 | `0014_approvals.sql` | `approval_requests` 审批状态与单次核销 |
| 0015 | `0015_session_mode.sql` | `sessions.mode`（历史 `work`/`code` 字段兼容保留） |
| 0016 | `0016_message_supersession.sql` | `messages.superseded_by` 重试/编辑替换历史 |
| 0017 | `0017_generated_files.sql` | 历史生成文本下载表 |
| 0018 | `0018_workspace_navigation.sql` | 工作区最近打开时间 |
| 0019 | `0019_file_outputs.sql` | 文件输出意图、单次确认 token 与操作来源记录 |
| 0020 | `0020_host_controller.sql` | `workspace_bindings`（宿主路径/设备号/inode）、原生执行与网站状态表 |
| 0021 | `0021_legacy_workspace_quarantine.sql` | 旧 `/workspaces` 来源不明行标记为 `rebind_required` |
| 0022 | `0022_native_interactive.sql` | 交互式原生进程状态与 `native_stdin_writes` 单次写入审计 |
| 0023 | `0023_approval_batches.sql` | `approval_requests.batch_id` / `batch_index` 批审批聚合 |
| 0024 | `0024_attempts.sql` | `tool_calls.attempt` 重试审计计数 |
| 0025 | `0025_workspace_containers.sql` | `workspace_containers` 容器身份、镜像 ID、租约与回收状态 |
| 0026 | `0026_site_workdir.sql` | `workspace_services.workdir` 持久化站点启动目录 |
| 0027 | `0027_memory_usage_index.sql` | 模型请求快照按记忆 ID 统计注入次数的索引 |
| 0028 | `0028_task_history.sql` | 带消息来源的工作区任务经历与索引 |
| 0029 | `0029_user_skills.sql` | 账户内用户技能包表（`enabled` 默认关闭，`revision` 乐观并发） |
| 0030 | `0030_container_cleanup.sql` | `workspace_containers.cleanup_pending` 与 `container_invocations` 调用收尾台账 |

> **历史勘误说明**：旧版文档曾误将 `0027_memory_usage_index.sql` 重复登记为 `0026_memory_usage_index.sql`，实际 `0026` 仅有 `0026_site_workdir.sql`，当前全部迁移文件共 **30** 项。
