# 宿主主控与执行边界

本文档以 `src/chagent/execution.py`、`src/chagent/web/app.py`、`src/chagent/web/tenants.py`、`src/chagent/tools/sandbox.py`、`src/chagent/tools/site.py` 和 `src/chagent/hostexec/` 为依据，准确界定当前各运行模式的执行边界、容器常驻守护进程与多账户限制。

---

## 1. 三轴执行模型（`src/chagent/execution.py`）

Chagent 的执行能力由 `resolve()` 从环境变量开关推导，不单独手工指定：

- **`boundary`**：`container`（命令在容器内运行）或 `none`（无命令执行边界）。
- **`capability`**：`full`（开放命令/测试工具）或 `read-only`（仅文件读写与搜索）。
- **`gate`**：`none`（免审批）或 `approval`（执行与不可逆写入需网页审批）。

**硬规则**：只有 `boundary=container` 且 `capability=full` 允许注册执行工具；默认本机 `configured` 档开启 `CHAGENT_ALLOW_HOST_COMMANDS=true` 会在启动时被直接拒绝。

---

## 2. 不同运行模式的实际能力差异

`src/chagent/web/app.py:193` 在创建 Web 应用时默认始终初始化 `AccountStore()` 并经 `TenantRuntimes` 启动（`_native_allowed=False` 且绑定 `_workspace_guard`）。因此，**全部正式 Web 入口（宿主主控、离线演示、历史 Compose 入口）均经过本机账户运行时**；非账户单租户路径仅用于内部测试接缝（`_test_without_accounts=True` 或直接传入 `_tenant=True`）。

| 维度 | 宿主主控（正式默认 Web 入口） | 离线诊断演示（`--demo` Web 入口） | 历史纯容器化入口（`compose.yaml`） | 内部 / 测试单租户接缝（非正式入口） |
| :--- | :--- | :--- | :--- | :--- |
| **是否经过账户运行时** | 是（`AccountStore` + `TenantRuntimes`） | 是（`AccountStore` + `TenantRuntimes`） | 是（`AccountStore` + `TenantRuntimes`） | 否（`_test_without_accounts=True`） |
| **工作区目录范围** | 严格限定当前账户 `data/<uid>/workspace/` 及子目录 | 严格限定当前账户 `data/<uid>/workspace/` 及子目录 | 账户个人目录（受 `CHAGENT_WORKSPACE_ROOT` / `_workspace_guard` 约束） | 允许合规宿主目录（禁止源码目录） |
| **命令与测试执行边界** | 每工作区独立 Docker 容器（`chagent-ws-<hash>`） | **禁用**（无命令工具） | 主控自身所在容器 | 每工作区独立 Docker 容器 |
| **容器内常驻 `command_daemon`** | 启用（`Sandbox.supports_daemon=True`） | 不适用 | 不适用（直接子进程） | 启用 |
| **宿主原生命令（`host_exec` / `host_process`）** | **禁用**（`_native_allowed=False`） | **禁用** | **禁用** | 仅在显式 `_native_allowed=True` 时可用 |
| **写入审批门禁（`WriteGate`）** | 宿主主控入口默认 `CHAGENT_APPROVAL=on-request`：新建普通文件免问，覆盖/补丁/敏感配置路径聚合单卡审批 | 按 `CHAGENT_APPROVAL` | `compose.yaml` 覆盖为 `untrusted` | 按配置 |
| **缺执行镜像时的降级行为** | 页面可用（历史/文件编辑照常），状态行提示原因，触发执行时返回 503，建镜像后点「重新检查」恢复 | 不依赖镜像 | 启动校验失败 | 同宿主主控 |

> **重要澄清**：历史文档中描述的“任意宿主目录自由切换”和“网页逐次审批执行 macOS 宿主原生命令（`host_exec` / `host_process`）”在正式多账户 Web 入口中均已关闭（源码依据：`src/chagent/web/tenants.py:70-72`）。

---

## 3. 工作区容器生命周期、常驻守护进程与 `site` 工具

### 容器隔离策略（`src/chagent/tools/container_policy.py`）
- 每个工作区按规范化宿主路径哈希命名 `chagent-ws-<sha256[:20]>`，仅 bind 挂载该工作区目录并挂载独立 `/cache` 卷。
- 端口仅发布至 `127.0.0.1`；环境变量不传入模型 API Key 与数据库凭据；每次 run 使用私有 `HOME`/`TMPDIR`（`/tmp/chagent-run-<run_id>`），run 结束自动清理。
- 打开工作区即创建/预热容器；空闲超过 `CHAGENT_CONTAINER_IDLE_SECONDS`（默认 1800s，0 关闭）且无活动 run/站点时由后台回收。

### 常驻命令守护进程（`command_daemon.py` + `daemon_client.py`）
- 宿主主控模式下，`ExecCommandTool`（非 `yield_time_ms`）和 `RunTestsTool` 优先通过 `Sandbox.run_in_daemon()` 复用每容器一条持久 `docker exec -i` 长连接，由容器内单线程 `selectors` 循环多路复用命令与流式输出。
- **精确故障与清理语义（严格区分三类情况）**：
  1. **守护进程启动或 `ping/pong` 握手失败**（命令尚未启动）：`run_in_daemon()` 关闭失败连接并返回 `None`，调用方自动回退到一次性监督器 `command_worker.py`（`wrap()`）。
  2. **命令已开始执行后连接断开或异常**：**绝不静默重跑**，立即调用 `finish_invocation(..., clean_exit=False)` 经独立 `docker exec ... stop` 尝试确认子进程清理并向上抛出错误。
  3. **清理状态无法确认**：持久化 `workspace_containers.cleanup_pending=true` 并阻止容器复用，需停止活动站点后显式重建容器。
- **生命周期协作**：在 `rebuild_container()`、`_remove_container()`、`reap_idle_containers()` 与 `reap_orphan_containers()` 执行 `docker top` 前，会自动关闭该容器的空闲守护进程。

### 网站管理工具有独立执行路径（`src/chagent/tools/site.py`）
- 实际注册的工具名为单一工具 **`site`**，通过 `action` 参数区分操作（`start` / `status` / `stop` / `probe` / `logs`），例如：
  ```json
  {"action": "start", "command": "npm run dev", "port": 3000}
  ```
- **`site` 不经过 `command_daemon.py`**：它直接通过 `Sandbox._docker()` 调用 `docker exec --detach`、`docker exec`、`docker port` 与 `site_worker.py` 管理跨 run 持久运行的本地网站进程。
- **已知源码提示文字滞后**：`src/chagent/tools/command.py:75` 的报错提示目前仍写着 `"Use site_start for a persistent website..."`，实际注册工具为 `site`（`action="start"`），文档与调用方应以 `src/chagent/tools/site.py` 为准。

---

## 4. 已知限制与历史方案归档

1. **宿主主控档的 `exec_command` 暂不支持 `yield_time_ms`**：持久 Web 服务通过 `site`（`action="start"` / `"status"` / `"probe"` / `"logs"` / `"stop"`）管理；容器内临时后台进程支持列入 [ROADMAP.md](../ROADMAP.md#m3-4容器内临时后台进程支持)。
2. **不提供 PTY**：容器与单租户原生执行均无伪终端（PTY），一次性命令 stdin 为 `/dev/null`。
3. **历史方案说明**：`compose.yaml` 容器主控入口与 `chagent.hostexec.service` 终端审批代理属于历史兼容路径，不作为当前多账户自主建站主入口。
