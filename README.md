# Chagent

轻量、可审计、面向工程任务的本地 Agent 系统：宿主机直接读写与静态检查、每工作区独立 Docker 容器常驻执行、PostgreSQL 全链路持久化、本机多账户隔离与内置自主评测平台。

## 核心能力（以当前代码为准）

- **统一工具面与零摩擦编辑（M1 已实现）**：内置文件读写、搜索、多文件编辑/补丁、命令执行、测试运行、建站管理（`site`）与技能读取；服务端自动按 `(run, path)` 追踪文件 SHA-256 乐观锁，写后在 300ms 软预算内运行语法与致命 lint 检查（仅反馈、不阻断落盘）。
- **宿主直读 + Docker 常驻执行（P0 已实现）**：文件读写、搜索与静态检查在宿主机直接执行；项目命令与测试在每工作区独立 Docker 容器内的常驻守护进程（`command_daemon.py`）中执行。若守护进程**启动或握手失败**，自动回退一次性监督器（`command_worker.py`）；若命令**已开始执行后断开**，绝不静默重跑，而是进入清理确认或 `cleanup_pending`。站点服务（`site`）通过独立 `docker exec --detach` 路径运行。
- **可检查上下文与 Prompt Caching（P0 已实现）**：固定系统前缀、虚拟 `/workspace` 出口路径保护、Anthropic 显式 `cache_control` 断点、OpenAI `prompt_cache_key`、投机与后置上下文压缩、长期记忆。
- **本机多账户隔离与 Web 工作台**：所有正式 Web 入口（含宿主主控、离线演示、Compose）均经过本机账户运行时，各账户拥有独立 PostgreSQL schema（`chagent_user_<uuid>`）与个人工作区（`data/<uuid>/workspace/`），并禁用任意宿主目录访问与宿主原生命令执行。
- **内置自主评测平台（`eval/`）**：面向管理员的本地评测 Web 入口，支持冻结用例、两臂对照实验、容器独立判分、费用门禁与 Terminal-Bench 桥接。

## 快速启动与首次部署

### 前置依赖

- Python 3.11+ 与 `uv`
- Docker 运行时（工作区容器执行；使用宿主主控脚本时也用于启动 Compose PostgreSQL）
- 本机 PostgreSQL（仅离线演示、直连本机库或单独运行数据库集成测试时需要）

### 1. 安装依赖与准备 `.env`

```sh
uv sync
cp -n .env.example .env
```

在 `.env` 中配置必填项：

1. **模型供应商密钥**（任选其一，详见 [模型配置](docs/configuration/models.md)）：
   - `OPENAI_API_KEY` / `DEEPSEEK_API_KEY` / `ANTHROPIC_API_KEY` / `DASHSCOPE_API_KEY`
   - 若同时配置多把密钥，必须显式设置 `CHAGENT_PROVIDER`。
2. **Compose 必填变量**（使用 `start-host-controller.command` 或 `docker compose` 时必填）：
   - `CHAGENT_DB_PASSWORD`：随机强密码（`python3 -c 'import secrets; print(secrets.token_urlsafe(36))'`）。
   - `CHAGENT_WORKSPACES`：本机已存在的绝对目录路径（`compose.yaml` 在解析阶段强制校验，即使仅执行 `docker compose up -d db` 也必须提供）。

### 2. 构建工作区执行镜像

```sh
docker build -t chagent:local .
# 若本机 BuildKit 报权限错误，改用：
# DOCKER_BUILDKIT=0 docker build -t chagent:local .
```

### 3. 启动入口

| 场景 | 启动命令 | 默认端口 | 数据库来源 |
| :--- | :--- | :--- | :--- |
| **宿主主控（推荐正式入口）** | `./scripts/start-host-controller.command '/绝对路径/起始目录'` | `127.0.0.1:8765` | Compose PostgreSQL（`127.0.0.1:5433/chagent`） |
| **离线诊断演示（不调模型）** | 首次 `createdb chagent`，后运行 `PYTHONPATH=src uv run --env-file .env ./scripts/start.command --demo` | `127.0.0.1:8765` | 本机 PostgreSQL（`CHAGENT_DATABASE_URL`） |
| **自主评测平台（需管理员）** | `./scripts/start-eval-platform.command` | `127.0.0.1:8766` | 优先 `CHAGENT_EVAL_DATABASE_URL`，未设时回退 `CHAGENT_DATABASE_URL`（使用独立 `chagent_eval_<uuid>` schema） |
| **纯容器化入口（历史兼容）** | `docker compose up --build` | `127.0.0.1:8765` / `8080` | Compose PostgreSQL（`db:5432/chagent`） |

> 若需让评测平台连接同一套 Compose PostgreSQL，请在 `.env` 中设置 `CHAGENT_EVAL_DATABASE_URL`（或 `CHAGENT_DATABASE_URL`）为 `postgresql://chagent:<CHAGENT_DB_PASSWORD>@127.0.0.1:5433/chagent`。

### 4. 首次登录、管理员配置与工作区准备

1. **账户存储目录**：默认位于 `~/Library/Application Support/Chagent/accounts/`（权限 `0700`），可通过环境变量 `CHAGENT_ACCOUNT_DIR` 覆盖为其他本机私有目录（不能为符号链接）。
2. **首次注册与管理员初始化**：
   - 首次启动会自动在账户目录生成权限 `0600` 的一次性 `setup-code` 文件（默认 `~/Library/Application Support/Chagent/accounts/setup-code`）。
   - 打开 `http://127.0.0.1:8765` 完成注册（用户名 3–32 位，密码 12–256 位）；普通注册创建普通用户，在管理员配置入口输入 `setup-code` 文件内容即可将账户升级为管理员。
   - **权限差异**：普通账户仅可访问自己的个人工作区、会话、记忆与用户技能；仅管理员可登录评测平台（`:8766`）、管理其他账户角色或停用账户（不能停用或降级最后一位管理员）。管理员同样不具备跨账户读取他人工作区或会话的接口权限。
3. **个人工作区与导入已有项目**：
   - 每个账户的允许访问根固定在 `<账户目录>/data/<用户UUID>/workspace/`（页面工作区弹窗仅浏览该目录树，并支持「新建并打开」子目录）。
   - 若要让 Agent 处理宿主机已有项目（如 `~/Desktop/my-app`），请将项目复制或克隆到当前账户的 `data/<用户UUID>/workspace/` 下再在页面打开。
4. **首次模型与 Docker 能力自检**：
   - 运行 `PYTHONPATH=src uv run --env-file .env python -m chagent.config show` 核对最终解析的供应商、模型与密钥来源（不打印密钥、不发网络请求）。
   - 登录后在工作区界面确认输入框上方未提示“代码执行不可用”；若此前未建镜像，建好 `chagent:local` 后点击页面「重新检查」（或 `POST /api/isolation/check`）即可原地恢复，无需重启主控。

### 5. 常见启动报错

- **`Set CHAGENT_WORKSPACES to an existing absolute directory`**：`.env` 缺少 `CHAGENT_WORKSPACES` 或目录不存在。
- **`CHAGENT_DB_PASSWORD is required for Compose database`**：`.env` 未设置 `CHAGENT_DB_PASSWORD`。
- **`Account directory must be owner-only (0700)`**：执行 `chmod 700` 修正 `CHAGENT_ACCOUNT_DIR` 权限。
- **前端测试或本地回环请求异常**：宿主若注入了 `NODE_OPTIONS` 或代理变量，测试时加上 `env -u NODE_OPTIONS NO_PROXY=127.0.0.1,localhost`。

## 文档导航

| 文档 | 内容 |
| :--- | :--- |
| [docs/README.md](docs/README.md) | 文档总目录与维护约定 |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | 当前真实系统架构、数据流、执行边界与实现状态 |
| [docs/ROADMAP.md](docs/ROADMAP.md) | M2–M4 开发路线图、任务规格与量化验收指标体系 |
| [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) | 开发环境、安装机制、核心模块职责与工程规范 |
| [docs/TESTING.md](docs/TESTING.md) | 测试分层、回归命令、四类性能基准与验收口径 |
| [docs/EVALUATION.md](docs/EVALUATION.md) | 自主评测平台、实验协议、判分规则与费用门禁 |
| [docs/configuration/models.md](docs/configuration/models.md) | 模型供应商预设、预算、超时与环境变量优先级 |
| [docs/configuration/database.md](docs/configuration/database.md) | PostgreSQL 配置、30 项迁移清单与多账户 schema 隔离 |
| [docs/execution/host-controller.md](docs/execution/host-controller.md) | 宿主主控、Docker 执行边界、常驻守护进程与多账户限制 |
| [docs/benchmarks/terminal-bench.md](docs/benchmarks/terminal-bench.md) | Terminal-Bench / Harbor 接入架构与当前状态 |
