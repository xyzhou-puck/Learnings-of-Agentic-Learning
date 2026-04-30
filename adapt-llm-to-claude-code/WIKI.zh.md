# 把自研模型接入 Claude Code

本文档记录如何把一个非 Anthropic 的模型（自研模型 / 开源模型 / 其他厂商模型）接到 Claude Code（下称 CC）。

> English version: see [WIKI.en.md](./WIKI.en.md)

---

## 1. CC 的接口本质

CC 是一个 **Anthropic Messages API 客户端**。它通过 HTTP 把对话发到一个 base URL，期望对方按 Anthropic 协议回复。换句话说——**只要你的服务说 Anthropic 的"方言"，CC 就认你是 Claude**。

**关键端点**：`POST /v1/messages`

**关键环境变量**：

| 变量 | 作用 |
|---|---|
| `ANTHROPIC_BASE_URL` | API base，CC 会向 `<base>/v1/messages` 发请求 |
| `ANTHROPIC_AUTH_TOKEN` 或 `ANTHROPIC_API_KEY` | 鉴权 token，会放进 `Authorization: Bearer ...` 或 `x-api-key` 头 |
| `ANTHROPIC_MODEL` | CC 默认请求的模型名 |
| `ANTHROPIC_DEFAULT_HAIKU_MODEL` / `..._SONNET_MODEL` / `..._OPUS_MODEL` | 不同档位映射，省钱用 |
| `ANTHROPIC_SMALL_FAST_MODEL` | 标题生成、补全等"小活"用的模型 |

**优先级坑**：`~/.claude/settings.json` 里的 `env` 字段 **优先级高于** shell 环境变量。如果改 shell 环境变量没生效，去看这个文件。

调试技巧：`claude --debug`，日志写在 `~/.claude/debug/<uuid>.txt`，能看到 CC 实际连的 URL、是否有 OAuth token 覆盖等。

---

## 2. Anthropic Messages API 协议要点

### 2.1 请求体（CC → 你的服务）

```json
{
  "model": "claude-opus-4.7",
  "max_tokens": 8192,
  "stream": true,
  "system": "<很长的 system prompt，含工具说明、安全声明等>",
  "tools": [
    {
      "name": "Bash",
      "description": "...",
      "input_schema": {"type":"object","properties":{...}}
    }
  ],
  "messages": [
    {"role": "user", "content": "帮我列一下当前目录"},
    {"role": "assistant", "content": [
      {"type":"text","text":"好的"},
      {"type":"tool_use","id":"toolu_xxx","name":"Bash","input":{"command":"ls"}}
    ]},
    {"role": "user", "content": [
      {"type":"tool_result","tool_use_id":"toolu_xxx","content":"file1\nfile2"}
    ]}
  ]
}
```

注意：

- `messages[].content` 既可以是字符串，也可以是**数组**（含多种 block 类型）
- 工具结果以 `role:"user"` 角色回传，里面是 `tool_result` block
- CC 默认 `stream: true`，期望 SSE 响应

### 2.2 响应（你的服务 → CC，SSE 流式）

事件序列**固定**：

```
message_start
  ├─ content_block_start    ┐
  ├─ content_block_delta    │ 每个内容块一组（可重复）
  ├─ content_block_stop     ┘
  ├─ ping                     （任意时刻心跳）
message_delta
message_stop
```

content block 有几种 type：

| type | delta 类型 | 用途 |
|---|---|---|
| `text` | `text_delta` | 普通回复 |
| `thinking` | `thinking_delta` + `signature_delta` | extended thinking |
| `tool_use` | `input_json_delta` | **调用工具** |

**调用工具没有专门的 event**，复用 `content_block_*`，靠 `content_block.type=="tool_use"` 区分。

### 2.3 工具调用的流式细节

`tool_use` block 的 `input` 字段是**流式拼出来的字符串**，不是一次性给 JSON 对象：

```
event: content_block_start
data: {"index":1,"content_block":{
  "type":"tool_use","id":"toolu_xxx","name":"Bash","input":{}
}}

event: content_block_delta
data: {"index":1,"delta":{"type":"input_json_delta",
       "partial_json":"{\"command\":\"ls"}}

event: content_block_delta
data: {"index":1,"delta":{"type":"input_json_delta",
       "partial_json":" -la\"}"}}

event: content_block_stop
data: {"index":1}
```

客户端要把所有 `partial_json` 按顺序拼起来再 `JSON.parse`。中途字符串是非法 JSON，不要试图增量解析。

### 2.4 stop_reason

`message_delta` 里的 `delta.stop_reason` 告诉客户端为什么停：

| 值 | 含义 |
|---|---|
| `end_turn` | 正常结束（纯文本回答） |
| `tool_use` | 流里有 tool_use，客户端要执行工具后再回来 |
| `max_tokens` | 触达 token 上限 |
| `stop_sequence` | 撞到停止序列 |

CC 据此决定是否进入下一轮。

---

## 3. SSE 协议本身

一种基于 HTTP 的**单向流式**协议——服务器保持连接，把消息一条条推给客户端。LLM 流式接口的事实标准。

**HTTP 响应头**：
```
Content-Type: text/event-stream
Cache-Control: no-cache
Connection: keep-alive
```

**报文格式**：
```
event: <类型>
data: <负载，纯文本，通常是 JSON 字符串>
                           ← 空行 = 一条事件结束
event: <下一类型>
data: <下一负载>
```

**实现要点**：

- 每写完一条事件 **必须 `flush()`**，否则字节卡在缓冲区，"流式"效果就没了
- 反向代理（nginx）默认会缓冲，要加 `proxy_buffering off;` 或 `X-Accel-Buffering: no` 头
- 长生成要发心跳（`event: ping`）防超时
- `data:` 内不能有裸换行，要转义或拆多行

---

## 4. 谁来解析 tool_calls

LLM 本身**只会吐 token**，工具调用是**推理服务**在出口处解析出来的结构化字段。

### 4.1 完整链路

```
[原始 LLM]              纯文字 token 流："<tool_call>{...}</tool_call>"
    ↓
[推理服务 tool parser]  扫 token 流，识别工具标记，抽出 JSON
    ↓
[API 层]                序列化成 OpenAI / Anthropic 风格的 HTTP 响应
    ↓
[协议适配器 / LiteLLM]  跨厂商协议互转
    ↓
[Claude Code]           执行工具
```

### 4.2 训练时的格式约定

每家模型在 SFT 阶段被训练成"遇到工具就按 XX 格式输出"，格式不统一：

| 模型家族 | 工具调用原生格式 |
|---|---|
| Llama 3.1+ | `<\|python_tag\|>{"name":"...","parameters":{...}}` |
| Qwen 2.5+ | `<tool_call>{"name":"...","arguments":{...}}</tool_call>` |
| Mistral | `[TOOL_CALLS] [{...}]` |
| DeepSeek | XML + JSON 混合 |
| GPT / Claude / Gemini | 闭源，使用内部 special tokens |

system prompt 里也会**渲染工具描述**给模型看（一般 tokenizer 的 chat template 自带）。

### 4.3 vLLM 为例的解析器

vLLM 的 `vllm/entrypoints/openai/tool_parsers/` 下每个模型家族一个 parser。启动时指定：

```bash
vllm serve Qwen/Qwen2.5-7B-Instruct \
  --enable-auto-tool-choice \
  --tool-call-parser hermes
```

解析器三步：检测分隔符 → 累积内容 → JSON 解析填字段。

**流式更复杂**：要做状态机，边收 token 边推 delta 给客户端，几百行代码。

---

## 5. 接入方案

按工作量从小到大：

### 方案 A：用 LiteLLM Proxy（推荐）

LiteLLM 支持 100+ 模型供应商，**同时暴露 OpenAI 和 Anthropic 兼容端点**，自动做协议转换。

`config.yaml`：
```yaml
model_list:
  - model_name: claude-opus-4.7
    litellm_params:
      model: openai/gpt-4o
      api_key: sk-xxx
  - model_name: claude-haiku-4.5
    litellm_params:
      model: openai/gpt-4o-mini
      api_key: sk-xxx
```

```bash
litellm --config config.yaml --port 4000
```

接 CC：
```powershell
$env:ANTHROPIC_BASE_URL = "http://127.0.0.1:4000"
$env:ANTHROPIC_AUTH_TOKEN = "sk-anything"
$env:ANTHROPIC_MODEL = "claude-opus-4.7"
claude
```

支持的后端前缀：`openai/`、`azure/`、`gemini/`、`bedrock/`、`vertex_ai/`、`ollama/`、`groq/`、`together_ai/`、`huggingface/` 等。

**自研模型**：让你的服务暴露 OpenAI 兼容接口，用 `openai/your-model` 前缀；或实现 LiteLLM 的 `CustomLLM` 类。

### 方案 B：自研模型已有 OpenAI 兼容接口

直接把它套在 LiteLLM proxy 后面，参考方案 A。

### 方案 C：从零写一个适配器

适合自研模型协议很特殊、或想完全控制行为的场景。本质是写一个 HTTP 服务：

1. 接收 `POST /v1/messages`
2. 把 Anthropic 格式的 messages / tools / system 翻译成自研模型的输入
3. 调自研模型推理
4. 把模型输出（含工具调用）翻译成 Anthropic SSE 流回吐

参考实现：本目录下 [`mock_server.py`](./mock_server.py) 是一个最小 demo（写死返回 Bash 工具调用），可以作为骨架。

---

## 6. Anthropic ↔ OpenAI 协议对照

接 LiteLLM 或自己写转换层时会用到：

| Anthropic | OpenAI | 备注 |
|---|---|---|
| `system` 顶层字段 | `messages[0].role="system"` | OpenAI 把 system 也放在 messages 里 |
| `messages[].content` 数组（多 block） | 字符串 / 多模态数组 | Anthropic 表达力更强，要拍平 |
| `tool_use` block | `tool_calls[]` | 字段结构差很多 |
| `tool_result` block (role=user) | `role="tool"` 单独消息 | 要拆出来 |
| `input_json_delta.partial_json` | `delta.tool_calls[].function.arguments` | 流式拼接逻辑不同 |
| `stop_reason: "tool_use"` | `finish_reason: "tool_calls"` | |
| `stop_reason: "end_turn"` | `finish_reason: "stop"` | |
| `thinking` block | （无对应） | 丢弃或塞 reasoning_content |

---

## 7. 调试与排错

### 7.1 验证 CC 真的连到了你的服务

`claude --debug`，看日志里的：

- `globalEnv keys:` —— shell 环境变量是否传进来了
- `settingsEnv keys:` —— `~/.claude/settings.json` 里设了什么 env
- `[API:request]` —— 实际请求 URL
- `is not a first-party Anthropic host` —— 这条出现说明 CC 走了你的 base URL

最直接判定：你的服务收到 `POST /v1/messages` 请求 = 路由对了。

### 7.2 常见坑

| 现象 | 原因 |
|---|---|
| 设了 env var 但 CC 没连过来 | `settings.json` 的 env 优先级更高，覆盖了 shell |
| CC 还是回真 Claude 答案 | 之前 OAuth 登录过，凭据缓存了；`/logout` 或删 `~/.claude/.credentials.json` |
| 工具调用没触发 | `stop_reason` 没设成 `"tool_use"`；或 `name` 字段大小写不对 |
| 工具参数解析失败 | `partial_json` 拼起来不是合法 JSON；检查转义 |
| 流"卡住"几十秒才出 | 没 `flush()`，或反向代理在缓冲 |
| 长任务中途断 | 网关超时，要发 `ping` 心跳 |
| `tool_search` 警告 | 非官方 host 自动禁用，对功能无影响 |

### 7.3 工具名要严格匹配

CC 的内置工具名（大小写敏感）：`Bash`、`Read`、`Edit`、`Write`、`Grep`、`Glob`、`Agent`、`TaskCreate`、`WebFetch`、`WebSearch` 等。`name` 字段写错 → CC 报"No such tool available"。

---

## 8. 推荐路径

1. **第一步**：先用 [`mock_server.py`](./mock_server.py) 跑通整条链路，确认 CC 能连过来、能触发工具
2. **第二步**：搭 LiteLLM proxy，先用 OpenAI 模型验证 agent loop 工作正常
3. **第三步**：把自研模型接入：
   - 如果它能讲 OpenAI 兼容格式 → 改 LiteLLM 配置即可
   - 如果协议特殊 → 实现 `CustomLLM` 或自己写适配层
4. **第四步**：调优——system prompt 长度、工具调用准确率、流式延迟

---

## 9. 参考资源

- Anthropic Messages API 文档：https://docs.anthropic.com/en/api/messages
- Anthropic SSE 流式文档：https://docs.anthropic.com/en/api/messages-streaming
- LiteLLM Proxy：https://docs.litellm.ai/docs/proxy/quick_start
- LiteLLM Anthropic 端点：https://docs.litellm.ai/docs/anthropic_unified
- Claude Code 配置：https://docs.claude.com/en/docs/claude-code/settings
- vLLM 工具调用：https://docs.vllm.ai/en/latest/features/tool_calling.html
- 替代代理：claude-code-router、anthropic-proxy（GitHub 搜索）
