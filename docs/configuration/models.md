# 模型与推理配置

本文档以 `src/chagent/models/settings.py` 与 `src/chagent/config/__init__.py` 为唯一依据，说明模型供应商预设、预算/超时默认值、环境变量优先级及 Prompt Caching 行为。

---

## 1. 供应商预设（`PRESETS`）

| `CHAGENT_PROVIDER` | 对应密钥环境变量 | 默认 `base_url` | 默认模型 | 协议 (`api`) |
| :--- | :--- | :--- | :--- | :--- |
| `openai` | `OPENAI_API_KEY` | `https://api.openai.com/v1` | `gpt-5.4-mini` | `openai-chat` |
| `deepseek` | `DEEPSEEK_API_KEY` | `https://api.deepseek.com` | `deepseek-flash` | `openai-chat` |
| `anthropic` | `ANTHROPIC_API_KEY` | `https://api.anthropic.com/v1` | `claude-sonnet-4-6` | `anthropic-messages` |
| `qwen` | `DASHSCOPE_API_KEY` | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-plus` | `openai-chat` |
| `custom` | `CHAGENT_API_KEY` | 必填（`CHAGENT_BASE_URL`） | 必填（`CHAGENT_MODEL`） | `openai-chat` |

### 环境变量解析与优先级

1. **进程环境变量 > `--env-file` / 项目 `.env`**：启动器通过 `config/dotenv.py` 的 `load_missing()` 仅补充进程中缺失的变量。
2. **供应商自动推断**：未设 `CHAGENT_PROVIDER` 且仅配置了一把命名供应商密钥时，自动选用对应供应商；配置多把密钥时必须显式设置 `CHAGENT_PROVIDER`。
3. **自定义网关**：`CHAGENT_PROVIDER=custom` 必须同时提供 `CHAGENT_API_KEY`、`CHAGENT_BASE_URL` 和 `CHAGENT_MODEL`；URL 必须使用 `https://`（仅 `localhost` / `127.0.0.1` / `::1` 允许 `http://`）。
4. **`base_url` 覆盖顺序**：`CHAGENT_BASE_URL` >（仅 `openai` 时的 `OPENAI_BASE_URL`）> 预设默认值。
5. **Thinking 开关**：默认关闭（`False`）；优先级 `CHAGENT_THINKING` > `CHAGENT_REASONING`。
6. **配置诊断命令**：`PYTHONPATH=src uv run --env-file .env python -m chagent.config show`（打印最终解析结果与密钥来源变量名，不输出密钥值，不发网络请求）。

---

## 2. 预算、超时与重试默认值

以 `ModelSettings`（`src/chagent/models/settings.py`）和 `Settings`（`src/chagent/config/__init__.py`）代码默认值为准：

| 环境变量 | 代码默认值 | 说明 |
| :--- | :--- | :--- |
| `CHAGENT_CONTEXT_WINDOW` | `65536` | 应用层上下文窗口预算（必须大于 `max_tokens + 256`） |
| `CHAGENT_MAX_TOKENS` | `8192` | 单次模型请求最大输出 token |
| `CHAGENT_OUTPUT_TOKENS` | `min(max_tokens, 8192)` | 上下文预算中为回答预留的输出配额 |
| `CHAGENT_TOOL_RESULT_TOKENS` | `2000` | 单条工具结果对模型可见的 token 上限（超限产物化分页） |
| `CHAGENT_MODEL_TIMEOUT` | `60`（秒） | 单次模型 HTTP 请求超时 |
| `CHAGENT_RUN_TIMEOUT` | `600`（秒） | 单次 run 的推理预算（工具执行与审批等待期间暂停计时） |
| `CHAGENT_RUN_WALL_TIMEOUT` | `3600`（秒） | 单次 run 的总墙钟上限（含工具执行与审批等待） |
| `CHAGENT_RETRY_ATTEMPTS` | `2` | 仅对 `429` / `5xx` 重试（退避 `0.5s`, `1.5s`），范围 `0..5` |
| `CHAGENT_MAX_TURNS` | `48` | 单次 run 最大模型轮数（M1 将默认 `32` 与 `AgentRunner` 默认 `8` 统一提升至 `48`） |
| `CHAGENT_MAX_TOOL_CONCURRENCY` | `4` | 单 runner 工具并发槽位上限（`1..32`） |
| `CHAGENT_DEFERRED_TOOLS` | `true` | 是否对低频工具启用按需 `tool_search` 声明（`run_tests` / `process` 已在 M1 移出延迟集） |

---

## 3. Prompt Caching 与出口保护

- **Anthropic Messages（`models/transcript.py`）**：自动在 `system` 内容块、`tools[-1]` 以及**末尾非 `turn_note` 的最后一条可缓存历史内容块**打上 `cache_control: {"type": "ephemeral"}` 断点，防止每轮临时进度提示破坏历史缓存。
- **OpenAI Chat（`models/openai_chat.py`）**：仅当 `provider == "openai"` 且存在 `session_id` 时附加 `prompt_cache_key: "chagent:<session_id>"`，不向第三方 OpenAI 兼容端点发送该字段。
- **缓存审计**：`src/chagent/diagnostics/cache.py` 可离线从数据库 `model_calls` 统计前缀复用率与中断点（忽略滑动 `cache_control` 标记）。
- **出口路径保护（`models/outbound.py`）**：发往供应商前将当前工作区真实宿主路径投影为 `/workspace`；若最终报文仍含真实工作区路径或 Chagent 源码保护路径，直接拒发并记录事件。

---

## 4. 联网检索工具配置（可选）

- `CHAGENT_WEB_ACCESS`：默认 `off`；设为 `deepseek` 时启用 `web_search` 与 `web_fetch`（运行在 Agent 宿主机进程中，不受容器边界约束）。
- 密钥解析优先级：`CHAGENT_SEARCH_API_KEY` > `DEEPSEEK_API_KEY`。
