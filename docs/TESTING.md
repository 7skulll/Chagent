# 测试与性能基准指南

本文档定义 Chagent 的测试分层、回归执行命令、四类性能基准运行条件与验收状态口径。

---

## 1. 测试分层与跳过口径

Chagent 使用标准库 `unittest` 组织测试（位于 `tests/` 及 `eval/benchmarks/terminal_bench/tests/`），分为四层：

| 层级 | 触发条件 | 说明 |
| :--- | :--- | :--- |
| **L1 离线单元测试** | 默认全量运行 | 覆盖 Agent 循环、上下文、模型适配、本地文件/搜索/编辑、静态检查、守护进程本地模拟、评测逻辑等 |
| **L2 PostgreSQL 集成测试** | 设置 `CHAGENT_TEST_DATABASE_URL` | 每个用例自动创建独立临时 schema（`chagent_*_test_<hex>`），测后清理，不触碰业务表 |
| **L3 Docker 容器专项测试** | 设置 `CHAGENT_TEST_DOCKER=1` 且已构建 `chagent:local` | 验证容器边界、独立任务环境（E1–E4）、容器 trial 与收尾清理 |
| **L4 真实供应商端到端测试** | 显式运行 `eval` 平台 / 回归脚本 / `scripts/test_live_chain.py` | 产生真实 API 费用，必须经过预算门禁与预登记 |

> **严格口径**：**跳过（skipped）不等于通过**。未配置 `CHAGENT_TEST_DATABASE_URL` 或 `CHAGENT_TEST_DOCKER=1` 时，L2/L3 数据库与容器安全隔离测试会被跳过，严禁将其计入“已通过的安全隔离测试”。

---

## 2. 常用回归命令

> 运行前建议带 `env -u NODE_OPTIONS NO_PROXY=127.0.0.1,localhost`，避免宿主注入的 Node 代理 shim 或 HTTP 代理干扰本地回环与前端测试。

### L1 离线全量单元测试

```sh
env -u NODE_OPTIONS NO_PROXY=127.0.0.1,localhost PYTHONPATH=src \
  .venv/bin/python -m unittest discover -s tests -q
```

### L1 + L2 含 PostgreSQL 集成测试的完整回归

```sh
env -u NODE_OPTIONS NO_PROXY=127.0.0.1,localhost \
  CHAGENT_TEST_DATABASE_URL=postgresql:///chagent \
  PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -q
```

### P0 + M1 核心专项测试

```sh
env -u NODE_OPTIONS PYTHONPATH=src .venv/bin/python -m unittest \
  tests/test_m1_quality_foundation.py \
  tests/test_command_daemon.py \
  tests/test_model_adapters.py \
  tests/test_prompt_cache.py \
  tests/test_container_lifecycle.py \
  tests/test_search_tools.py \
  tests/test_edit_tool.py \
  tests/test_run_tests_tool.py -q
```

### M2 编码质量与验收专项

```sh
env -u NODE_OPTIONS CHAGENT_TEST_DATABASE_URL=postgresql:///chagent \
  PYTHONPATH=src:.:tests .venv/bin/python -m unittest \
  test_m2_quality_and_context test_work_plan test_run_tests_tool test_run_state \
  test_compaction test_compaction_fresh_window test_speculative_compaction -q
```

统一模式下，先看 `run_events` 中的 `verification_outcome`，再结合 `runs.status` 判断执行情况。执行正常结束时仍可能有未验证改动。回归测试需同时核对事件、返回结果与持久化警示。

- `completed_verified` 表示无待验证源码或修改后验证已通过且无遗留失败。
- `completed_partial` 列出未验证源码。达到两次拦截上限也必须保留这些路径。
- `verification_failed` 记录失败的套件、选择范围、用例及退出码。
- `unverifiable` 记录用户豁免、权限、环境或预算等原因。

`CHAGENT_COMPLETION_GATE=off` 关闭追加拦截，仍记录验证状态。统一模式默认注册只读工具 `repo_map`，可通过 `CHAGENT_REPO_MAP=off` 关闭。项目约定默认从工作区根加载。调用 `create_runner` 时可用 `working_directory` 指定约定作用域，目录必须位于工作区内。`CHAGENT_LOAD_AGENTS_MD=false` 关闭加载。

`CHAGENT_DIFF_CRITIC` 默认关闭。开启后，已通过门禁且达到阈值的任务最多发出一次独立审查请求。用 `model_calls.request->>'purpose' = 'diff_critic'` 核对调用及费用。专项测试使用模拟模型，不产生模型费用。

### L3 Docker 专项测试

```sh
docker image inspect "${CHAGENT_EXECUTOR_IMAGE:-chagent:local}" --format '{{.Id}}'
env -u NODE_OPTIONS CHAGENT_TEST_DOCKER=1 \
  CHAGENT_TEST_DATABASE_URL=postgresql:///chagent \
  PYTHONPATH=src:.:tests .venv/bin/python -m unittest test_task_runner test_container_trial -q
```

### Terminal-Bench 桥接测试

```sh
env -u NODE_OPTIONS CHAGENT_TEST_DATABASE_URL=postgresql:///chagent PYTHONPATH=src:.:tests \
  eval/benchmarks/terminal_bench/.venv/bin/python -m unittest discover \
  -s eval/benchmarks/terminal_bench/tests -q
```

---

## 3. 性能基准分类与运行条件

按外部依赖严格划分为四类：

### A. 纯离线内存基准（无数据库、无 Docker、无模型请求）

| 脚本 | 测量目标 | 运行命令 |
| :--- | :--- | :--- |
| `scripts/benchmark_agent_loop.py` | `AgentRunner._loop` 含真实上下文、文件读取与调度的框架耗时 | `PYTHONPATH=src .venv/bin/python scripts/benchmark_agent_loop.py --read-files` |
| `scripts/benchmark_context.py` | `ContextBuilder` 构建、投影与选轮耗时 | `PYTHONPATH=src .venv/bin/python scripts/benchmark_context.py` |

### B. PostgreSQL 集成基准（需可用 PostgreSQL，自动建删临时 schema）

| 脚本 | 必要条件与参数 | 运行命令 |
| :--- | :--- | :--- |
| `scripts/benchmark_event_path.py` | 必须设置 `CHAGENT_TEST_DATABASE_URL` 且必填 `--output <path>`（可选 `--repeats 30`）；需 `PYTHONPATH=src:scripts` | `CHAGENT_TEST_DATABASE_URL=postgresql:///chagent PYTHONPATH=src:scripts .venv/bin/python scripts/benchmark_event_path.py --output /tmp/event-bench.json --repeats 5` |
| `scripts/bench_write_path.py` | 通过 `Settings.from_env()` 读取 `CHAGENT_DATABASE_URL`（可选 `--repeats 5`、`--output <path>`） | `CHAGENT_DATABASE_URL=postgresql:///chagent PYTHONPATH=src .venv/bin/python scripts/bench_write_path.py --repeats 5 --output /tmp/write-bench.json` |

### C. Docker 执行基准（需可用 Docker 与 `chagent:local` 镜像）

- 当前仓库尚未提供独立 Docker 命令延迟压测脚本（**待补充**）。
- 本地 POSIX 子进程下的常驻守护进程微基准可通过 `tests/test_command_daemon.py` 与 `ContainerDaemonClient` 复测（不含 Docker CLI 通信开销）。

### D. 真实模型端到端基准（产生真实供应商费用）

- 通过 `eval/regression.py`、`eval/web.py` 评测平台或 `scripts/test_live_chain.py` 执行；必须先配置预算上限并预登记协议（详见 [EVALUATION.md](EVALUATION.md) 与 [ROADMAP.md](ROADMAP.md#5-量化验收指标体系)）。

---

## 4. 已验证离线参考记录（附环境与提交）

| 测量项 | 对应提交 | 环境与条件 | 结果 | 适用边界 |
| :--- | :--- | :--- | :--- | :--- |
| **L1 离线单测回归** | `a2bece8` | macOS, Python 3.13, 无 DB / 无 Docker | 运行 `1604`，通过 `1160`，跳过 `444`，失败 `0`（`28.375s`） | 仅覆盖离线单测，**不含** L2 DB 与 L3 Docker 隔离测试 |
| **M1 专项与相关单测** | `fb4369f` | macOS, Python 3.13, 离线 | 待在当前工作区统一复跑并记录完整通过/跳过数 | 仅 L1 离线 |
| **`benchmark_agent_loop.py --read-files`** | `a2bece8` | macOS, Python 3.13, 模拟模型与内存存储 | `1 turn / 0 prior`: `0.197 ms`；`8 turns / 0 prior`: `5.865 ms`；`8 turns / 180 prior`: `11.608 ms` | 纯 Python 调度框架耗时，不含网络与 DB |
| **本地 `command_daemon` 热调度** | `a2bece8` | macOS, Python 3.13, 本机 POSIX 子进程, 20 次 `/bin/sh -c true` | 冷启动 `26.25 ms/cmd` → 常驻热调度 `6.37 ms/cmd` | 未计入 Docker Desktop `docker exec` 开销 |
| **400 文件 `GrepTool` 扫描** | `a2bece8` | macOS, Python 3.13, 临时目录 400 个 `.py`（每文件 ~150 函数） | 优化前 `76.58 ms`（字面）/ `69.90 ms`（正则）→ 优化后 `52.82 ms` / `52.18 ms` | 合成目录微基准 |

---

## 5. 验收状态定义

项目文档与提交记录统一采用四级状态标注，禁止混用：

1. **功能实现完成**：源码已合入仓库，尚未经测试验证。
2. **专项测试通过**：对应新增/受影响模块单元测试通过（须列明用例文件与通过数）。
3. **完整回归通过**：全量 `unittest` 通过（须明确给出 `运行/通过/跳过/失败` 数量及是否启用了 PostgreSQL/Docker）。
4. **真实模型验证通过**：在真实模型供应商与真实目标环境（本机/Docker）下完成独立验证并留存可复算证据。

### M3 执行效率与并发控制专项

```bash
# L1 离线 + L2 真实 PostgreSQL（启用本地 PostgreSQL 时一并验证事务批量提交、reap_expired 与 recovery_note）
CHAGENT_TEST_DATABASE_URL=postgresql:///chagent PYTHONPATH=src .venv/bin/python -m unittest \
  tests/test_m3_path_locks_batch.py \
  tests/test_m3_manifest.py \
  tests/test_m3_prefetch.py \
  tests/test_m3_container_bg.py \
  tests/test_scheduler.py \
  tests/test_write_approval.py \
  tests/test_approval_flow.py \
  tests/test_recovery.py -v
```

覆盖范围：
- **M3-1（流式预取）**：首段只读预执行与写屏障截止、非法 `arguments_error` 拒绝预取、最终参数漂移丢弃、流中取消 / `DoneEvent` 后入库前取消 / 预取完成后消费前取消 / `queue_tool_calls` 与 `manifest_before` 失败零泄漏清理，以及 `tool_calls.status='running'` 正式取消转 `unknown`（开启与关闭开关双模式 3×3 验证；注：Anthropic 适配器在 `content_block_stop` 流中即时触发，OpenAI Chat 适配器在 `finish_reason` 后与 DB 落库并行）。
- **M3-2（端到端路径级写锁与批量 DB 提交）**：基于 `threading.Barrier` 的真实 `WriteFileTool`/`EditFileTool`/`ApplyPatchTool` 并发写验证、同路径 `call_index` 串行与版本冲突、与 `FileService.rename` 互斥、`WriteGate` 批量审批与逐调用核销、取消 `shield` 排空、批量提交失败不重放及真实 PostgreSQL 事务回滚与 `reap_expired` 恢复。
- **M3-3（增量/异步清单）**：增删改与全量扫描一致性、真实 `ApplyPatchTool` 删除（含 `.chagent/trash/<uuid>/{metadata.json,payload}` 回收站副作用）与部分提交失败回退全量扫描、越界/符号链接/超限安全回退、哈希期间文件并发修改不污染 `ManifestCache`、只读 run 跳过二次全树扫描与命令 run 强制全量扫描。
- **M3-4（容器内后台进程与异常恢复）**：`start_bg`/`list_bg`/`read_bg`/`stop_bg`/`stop_run_bg`、每后台进程独立 `command_worker` Linux subreaper 回收独立会话及多层后代进程、daemon 实例 generation 识别、容器 epoch 隔离过期回调、保守 Docker 容器存在性判定（`EXISTS`/`ABSENT`/`UNKNOWN`，`UNKNOWN` 永不解除 `cleanup_pending`）、清理失败释放已终止 run 活动租约并保持 `cleanup_pending` 持久化与阻止复用、显式 `rebuild_container()` 与空闲回收 `reap_idle_containers()` 恢复（重建后校验容器 ID 变化）、自然退出释放配额与 `CHAGENT_MAX_PROCESSES`/`CHAGENT_PROCESS_TIMEOUT` 生效、收尾先于最终清单与网络审计。
- **真实 Docker L3（`tests/test_m3_docker_bg.py` + `test_container_policy` + `test_task_runner` + `test_container_trial`）**：已在本机 Docker 29.4.1 + `chagent:local` 镜像 + 隔离 PostgreSQL 下实测全部通过（M3 23 文件专项 269/269 零跳过、L3 53/53 零跳过、L1+L2 全量 1709 运行/1614 通过/95 仅 Docker 跳过/0 失败）。
- **真实模型两臂性能对照（A/B）**：已在 `deepseek-flash` + 真实 PostgreSQL + 真实 Docker `chagent:local` 下完成 24 题交错配对（48 runs，总费用 \$0.8533），产物与可复算脚本位于 `eval/results/m3-final-acceptance-20261224/`。工程功能正式验收通过；端到端 P50 相对 M2 (`23abc25`) 下降 17.6%（全量成功）/ 22.7%（21 对双成功），未达 40% 规划目标（主因模型思考耗时占端到端 ~90% 及 OpenAI Chat 适配器在流尾发射 `ToolCallEndEvent`）。
