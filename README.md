# Chagent

**轻量、可审计、高效率的本地工程 Agent** —— 宿主直读 + Docker 常驻容器执行 + PostgreSQL 全链路持久化 + 内置自主评测平台。

## 核心特点

- **宿主直读 + Docker 常驻执行**：文件读写、代码搜索与静态检查在宿主机直接运行（毫秒级）；命令、构建、测试与建站服务在每工作区独立 Docker 容器内的常驻守护进程（`command_daemon`）中执行，兼顾安全边界与极低命令开销（~6ms 热调度）。
- **可检查、可恢复的全链路持久化**：PostgreSQL 记录完整对话历史、模型请求、工具调用、上下文快照、长期记忆与事件流；支持多账户本机个人空间隔离。
- **高效上下文与缓存**：固定前缀 `SECTION_ORDER`、Anthropic 显式 `cache_control` 断点、OpenAI `prompt_cache_key`、投机/后置压缩与大输出产物化。
- **Web 工作台 + 自主评测平台**：
  - 主工作台（默认 `http://127.0.0.1:8765`）：流式对话、右侧多标签文件编辑器、草稿恢复与冲突检测、分级写入/执行审批、一键建站交付、用户技能管理（`/skills`）。
  - 评测平台（默认 `http://127.0.0.1:8766`）：冻结用例、两臂对照实验、容器独立判分、Terminal-Bench 接入与费用门禁。

## 快速开始

### 1. 环境准备

需要 Python 3.11+、`uv`、本机 PostgreSQL 和 Docker 运行时。

```sh
uv sync
cp -n .env.example .env          # 填写模型供应商 API Key 与随机 CHAGENT_DB_PASSWORD
createdb chagent                 # 首次创建数据库

# 构建工作区执行镜像（只需构建一次）
docker build -t chagent:local .
# 若本机 BuildKit 报权限错误，改用：
# DOCKER_BUILDKIT=0 docker build -t chagent:local .
```

### 2. 启动入口

```sh
# 主工作台（宿主主控 + 每工作区 Docker 容器）
./scripts/start-host-controller.command '/绝对路径/用户工作区'

# 离线诊断演示（不调用真实模型）
uv run --env-file .env ./scripts/start.command --demo

# Agent 自主评测平台（需管理员账户登录）
./scripts/start-eval-platform.command

# 查看解析后的模型配置（不脱敏泄露 Key，不发起请求）
uv run --env-file .env python -m chagent.config show
```

可选文档解析依赖（PDF / Word / Excel）：

```sh
uv sync --extra documents
```

## 测试与基准

```sh
# 单元测试（项目未做 editable 安装，需带 PYTHONPATH=src；env -u NODE_OPTIONS 避免代理 shim 干扰）
env -u NODE_OPTIONS NO_PROXY=127.0.0.1,localhost PYTHONPATH=src \
  .venv/bin/python -m unittest discover -s tests -q

# 带 PostgreSQL 的完整回归
env -u NODE_OPTIONS NO_PROXY=127.0.0.1,localhost CHAGENT_TEST_DATABASE_URL=postgresql:///chagent \
  PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -q

# Docker 容器专项验证
env -u NODE_OPTIONS CHAGENT_TEST_DOCKER=1 CHAGENT_TEST_DATABASE_URL=postgresql:///chagent \
  PYTHONPATH=src:.:tests .venv/bin/python -m unittest test_task_runner test_container_trial -q

# Agent 主循环离线性能基准
PYTHONPATH=src .venv/bin/python scripts/benchmark_agent_loop.py --read-files
```

## 目录结构

```text
src/chagent/
├── agent/        # Agent 主循环、预算、流式写入、进度与工作计划
├── context/      # 上下文构建、投影、截断、选择与压缩
├── hostexec/     # 容器常驻守护进程 (command_daemon)、宿主机客户端、任务环境
├── models/       # OpenAI / Anthropic 适配、Prompt Caching、出口路径保护
├── tools/        # 文件/搜索/补丁/命令/测试/建站/网页/技能工具与审批调度器
├── memory/       # 长期记忆与异步提取
├── storage/      # PostgreSQL 仓库、迁移与事件缓冲
├── users/        # 本机多账户与租户隔离
└── web/          # FastAPI 接口与前端静态页
eval/             # 自主测试平台、两臂回归、容器判分、Terminal-Bench 桥接
docs/             # 架构文档与运维参考
tests/            # 1600+ 单元测试与集成测试
```

## 文档导航

- **[项目架构与演进蓝图](docs/ARCHITECTURE.md)**：系统架构、安全边界、P0 已交付优化与 M1–M4 路线图（核心必读）
- **[文档索引](docs/README.md)**：运维、模型配置、数据库、宿主执行与评测参考索引
