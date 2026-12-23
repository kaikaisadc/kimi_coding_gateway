# Kimi Coding Plan Gateway

轻量级纯 Python API 网关，用于将 OpenAI 兼容请求与 Anthropic (`/v1/messages`) 请求转发至 Kimi Coding Plan API (`api.kimi.com/coding`)，支持 Tools Calling、流式 SSE、并发分池治理、瞬态错误自动重试与可观测指标。

运行时依赖 100% 纯 Python（`starlette` + `uvicorn` + `httpx` + `python-dotenv`），在 Android Termux、树莓派及各类 Linux 环境下均可免编译秒装。

## 项目结构

```text
kimi_coding_gateway/
├── app/
│   ├── main.py             # 启动入口、鉴权与管理端点
│   ├── config.py           # 环境变量解析与校验
│   ├── proxy.py            # 请求分发
│   ├── normal_proxy.py     # 非流式代理
│   ├── stream_proxy.py     # 流式 SSE 代理
│   ├── proxy_utils.py      # 断连探测、超时计算与自动重试
│   ├── request_utils.py    # 消息兼容修复与请求头构造
│   ├── debug_utils.py      # JSONL 调试日志、脱敏与大小轮转
│   └── runtime.py          # 运行时与连接池管理
├── tests/                  # 纯离线自动化单元测试与端到端测试
│   ├── test_concurrency_runtime.py
│   ├── test_fix_reasoning.py
│   └── test_gateway_e2e.py
├── examples/live/          # 需启动网关并联网运行的手动验证脚本
├── requirements.txt        # 纯 Python 运行时依赖
├── requirements-dev.txt    # 可选开发/联网脚本依赖 (openai)
├── .env.example
└── run.sh
```

## 快速开始

### 1. 安装与配置

```bash
pip install -r requirements.txt
cp .env.example .env
# 编辑 .env 文件填入你的 KIMI_API_KEY
```

*(如果不想创建 `.env` 文件，网关也可以直接读取环境变量。)*

### 2. 启动服务

```bash
./run.sh
# 或
python3 -m app.main
```

### 3. 安全监听说明

为防止同一 Wi-Fi / 局域网内的其他设备盗用你的 API 额度，网关现在**默认仅监听本机 `127.0.0.1`**（Docker 镜像内默认设置 `GATEWAY_HOST=0.0.0.0`）。

如果你需要让局域网内的其他设备（例如电脑连手机上的网关）访问，请在 `.env` 中显式开启，并建议同时配置网关访问密钥：

```bash
GATEWAY_HOST=0.0.0.0
GATEWAY_API_KEY=change-me-to-a-strong-token
```

### 4. 客户端接入示例

#### OpenAI SDK / Cline / Cherry Studio
- **Base URL**: `http://127.0.0.1:8765/v1`
- **API Key**: 若未开启 `GATEWAY_API_KEY` 可填任意非空值；若已开启则填 `GATEWAY_API_KEY`
- **Model**: `kimi-for-coding`

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8765/v1",
    api_key="ignored",
)

response = client.chat.completions.create(
    model="kimi-for-coding",
    messages=[{"role": "user", "content": "你好"}],
)
```

#### Claude Code / Anthropic SDK (`/v1/messages`)
网关同时支持 `x-api-key` 与 `Authorization: Bearer` 鉴权，自动透传 `anthropic-version` / `anthropic-beta` 等协议头，且不会向 `/v1/messages` 请求注入仅适用于 OpenAI 的 `reasoning_effort` / `reasoning_content` 字段：

```bash
export ANTHROPIC_BASE_URL="http://127.0.0.1:8765"
export ANTHROPIC_API_KEY="ignored"   # 若设置了 GATEWAY_API_KEY，请填入对应密钥
export ANTHROPIC_MODEL="kimi-for-coding"
```

### 5. 客户端指纹（伪装层）

通过 `GATEWAY_CLIENT_PROFILE` 选择上游请求头指纹：

| Profile | 用途 | 请求头特征 |
| --- | --- | --- |
| `kimi-cli-apikey`（默认） | OpenAI / Anthropic 端点，API Key 模式 | `User-Agent: KimiCLI/<版本>` + Python OpenAI SDK 的 `X-Stainless-*`；OpenAI 端点用 `Authorization: Bearer`，Anthropic 端点只用 `x-api-key` |
| `kimi-cli-oauth` | 需要 OAuth 设备头时 | 在上一行基础上增加 `X-Msh-Platform/Version/Device-Name/Device-Model/Os-Version/Device-Id`，device_id 持久化于 `GATEWAY_DEVICE_ID_FILE` |
| `claude-code-apikey` | 模拟 Claude Code | `user-agent: claude-cli/<版本> (external, cli)`、`x-app: cli` + JS SDK 的 `X-Stainless-*`，只发 `x-api-key` |

- 入站的 `anthropic-*` 头只放行白名单内的 `anthropic-version` 与 `anthropic-beta`。
- 版本号默认可通过 `KIMI_CLI_USER_AGENT`、`GATEWAY_OPENAI_SDK_VERSION`、`GATEWAY_CLAUDE_CODE_USER_AGENT`、`GATEWAY_ANTHROPIC_SDK_VERSION`、`GATEWAY_NODE_RUNTIME_VERSION` 调整，随官方客户端升级同步更新即可。

## 核心特性与治理

### 并发分池与超时治理
- **双池隔离**：普通请求池和流式请求池相互独立（连接池、并发槽位、等待队列均隔离），避免长流把短请求饿死。
- **队列与总超时**：排队超过 `GATEWAY_UPSTREAM_QUEUE_TIMEOUT_SECONDS` 返回 `503`；总耗时超过 `GATEWAY_REQUEST_DEADLINE_SECONDS` 返回 `504`。
- **下游断连快速回收**：客户端断开后立即取消上游请求并归还并发槽位，记录 `499` 状态码。

### 上游瞬态故障自动重试
- 针对连接异常（`ConnectError`、`ConnectTimeout`、`PoolTimeout`、`RemoteProtocolError`）及上游 `429/502/503/504` 状态码，在**尚未向客户端写出响应数据前**按指数退避（带 ±20% 抖动）自动重试（默认最多重试 `GATEWAY_UPSTREAM_MAX_RETRIES=2` 次）。
- 自动解析上游 `Retry-After` 响应头：若等待时间在 `GATEWAY_UPSTREAM_RETRY_MAX_DELAY_SECONDS` 与剩余 deadline 内则按需等待后重试；若上游要求长时间冷却则直接透传响应给客户端。

### 有界与可轮转的 Debug JSONL 日志
开启 `GATEWAY_DEBUG=true` 后，每次请求与响应都会写入 `GATEWAY_DEBUG_JSONL_FILE`：
- **敏感信息自动脱敏**：`Authorization`、`x-api-key`、`Cookie` 等请求头自动掩码为 `***REDACTED***`。
- **内存有界**：单条请求/响应及流式 SSE 捕获上限为 `GATEWAY_DEBUG_MAX_BODY_BYTES`（默认 256 KB），超出部分标记 `_truncated: true`，防止长流式会话撑爆手机内存。
- **磁盘自动轮转**：单文件超过 `GATEWAY_DEBUG_MAX_FILE_BYTES`（默认 10 MB）自动滚动备份，最多保留 `GATEWAY_DEBUG_BACKUP_COUNT`（默认 3）个历史文件。

### 指标与观测端点
- `/`：基础状态 + 并发与重试配置 + 当前指标快照
- `/health`：轻量健康检查
- `/metrics`：完整 JSON 指标（含 `uptime_seconds`、`upstream_retry_total`、`status_counts`、`error_counts`、`active_streams`、首字节耗时与队列快照）

## 测试

无需启动服务、无需联网即可运行全部离线单元测试与端到端测试：

```bash
python3 -m unittest discover -s tests -v
```

如需在网关启动后运行手动联网验证脚本（需额外安装 `pip install -r requirements-dev.txt`）：

```bash
python3 examples/live/test_basic.py
python3 examples/live/test_tools.py
```

## 致谢与许可说明

本项目基于上游仓库 [yulate/kimi_coding_gateway](https://github.com/yulate/kimi_coding_gateway) 复刻并重构优化（包括纯 Python Starlette 迁移、并发与断连安全加固、Anthropic 协议头兼容、自动重试、有界日志轮转与完整离线测试套件）。

> [!NOTE]
> 上游仓库目前未附带显式开源许可证（`LICENSE`）文件。如需将本项目用于商业分发或再授权场景，请先联系上游原作者确认授权条款。
