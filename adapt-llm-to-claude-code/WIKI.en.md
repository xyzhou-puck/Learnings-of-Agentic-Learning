# Adapting a Custom LLM to Claude Code

This document describes how to plug a non-Anthropic model (your own model, an open-source model, or a model from another vendor) into Claude Code (CC).

> 中文版本：见 [WIKI.zh.md](./WIKI.zh.md)

---

## 1. What CC's interface really is

CC is just an **Anthropic Messages API client**. It speaks HTTP to a base URL and expects responses in the Anthropic protocol. In other words — **if your service speaks Anthropic's dialect, CC believes you are Claude.**

**Key endpoint**: `POST /v1/messages`

**Key environment variables**:

| Variable | Purpose |
|---|---|
| `ANTHROPIC_BASE_URL` | API base; CC sends requests to `<base>/v1/messages` |
| `ANTHROPIC_AUTH_TOKEN` or `ANTHROPIC_API_KEY` | Auth token, sent as `Authorization: Bearer ...` or `x-api-key` |
| `ANTHROPIC_MODEL` | Default model name CC requests |
| `ANTHROPIC_DEFAULT_HAIKU_MODEL` / `..._SONNET_MODEL` / `..._OPUS_MODEL` | Tier mapping, useful for cost optimization |
| `ANTHROPIC_SMALL_FAST_MODEL` | Model used for "small jobs" like title generation, completion |

**Precedence gotcha**: the `env` field in `~/.claude/settings.json` has **higher priority** than shell environment variables. If your shell env vars don't take effect, check that file.

Debugging tip: `claude --debug` writes logs to `~/.claude/debug/<uuid>.txt`, showing the actual URL CC connects to, whether OAuth tokens are overriding things, etc.

---

## 2. Anthropic Messages API protocol essentials

### 2.1 Request body (CC → your service)

```json
{
  "model": "claude-opus-4.7",
  "max_tokens": 8192,
  "stream": true,
  "system": "<long system prompt with tool docs, safety policy, etc.>",
  "tools": [
    {
      "name": "Bash",
      "description": "...",
      "input_schema": {"type":"object","properties":{...}}
    }
  ],
  "messages": [
    {"role": "user", "content": "list the current directory"},
    {"role": "assistant", "content": [
      {"type":"text","text":"sure"},
      {"type":"tool_use","id":"toolu_xxx","name":"Bash","input":{"command":"ls"}}
    ]},
    {"role": "user", "content": [
      {"type":"tool_result","tool_use_id":"toolu_xxx","content":"file1\nfile2"}
    ]}
  ]
}
```

Notes:

- `messages[].content` can be either a string **or an array** (containing multiple block types)
- Tool results are sent back with `role: "user"`, wrapped in a `tool_result` block
- CC defaults to `stream: true` and expects SSE responses

### 2.2 Response (your service → CC, SSE streaming)

The event sequence is **fixed**:

```
message_start
  ├─ content_block_start    ┐
  ├─ content_block_delta    │ one group per content block (repeatable)
  ├─ content_block_stop     ┘
  ├─ ping                     (heartbeat, can appear anywhere)
message_delta
message_stop
```

content block types:

| type | delta type | Purpose |
|---|---|---|
| `text` | `text_delta` | Regular reply |
| `thinking` | `thinking_delta` + `signature_delta` | Extended thinking |
| `tool_use` | `input_json_delta` | **Tool invocation** |

**There is no dedicated event type for tool calls.** They reuse `content_block_*` events; you distinguish them by `content_block.type == "tool_use"`.

### 2.3 Streaming details for tool calls

The `input` field of a `tool_use` block is a **string assembled incrementally**, not a JSON object delivered all at once:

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

The client must concatenate all `partial_json` chunks **in order**, then `JSON.parse` the result. Mid-stream the string is invalid JSON — don't try to parse incrementally.

### 2.4 stop_reason

The `delta.stop_reason` in `message_delta` tells the client why the stream ended:

| Value | Meaning |
|---|---|
| `end_turn` | Normal completion (text-only reply) |
| `tool_use` | Stream contained a tool_use; client must execute and come back |
| `max_tokens` | Hit token cap |
| `stop_sequence` | Hit a stop sequence |

CC uses this to decide whether to enter the next round.

---

## 3. SSE protocol itself

A **unidirectional streaming** protocol over HTTP — the server holds the connection open and pushes messages one by one. The de facto standard for LLM streaming APIs.

**HTTP response headers**:
```
Content-Type: text/event-stream
Cache-Control: no-cache
Connection: keep-alive
```

**Wire format**:
```
event: <type>
data: <payload, plain text, usually a JSON string>
                           ← blank line = end of one event
event: <next type>
data: <next payload>
```

**Implementation tips**:

- After writing each event, **call `flush()`** — otherwise bytes sit in the buffer and you lose the streaming effect
- Reverse proxies (nginx) buffer responses by default; set `proxy_buffering off;` or send `X-Accel-Buffering: no` header
- For long generations, send heartbeats (`event: ping`) to prevent timeouts
- `data:` cannot contain raw newlines — escape them or split across multiple `data:` lines

---

## 4. Who parses the tool_calls

The LLM itself **only emits tokens**. The structured tool call fields are produced by the **inference server** at the output stage.

### 4.1 Full pipeline

```
[Raw LLM]                token stream of plain text: "<tool_call>{...}</tool_call>"
    ↓
[Inference tool parser]  scans tokens, detects tool markers, extracts JSON
    ↓
[API layer]              serializes into OpenAI / Anthropic-style HTTP response
    ↓
[Protocol adapter]       cross-vendor translation (e.g. LiteLLM)
    ↓
[Claude Code]            executes the tool
```

### 4.2 Format conventions baked in at training time

Each model family is trained during SFT to "emit format X when calling a tool". The formats are not standardized:

| Model family | Native tool call format |
|---|---|
| Llama 3.1+ | `<\|python_tag\|>{"name":"...","parameters":{...}}` |
| Qwen 2.5+ | `<tool_call>{"name":"...","arguments":{...}}</tool_call>` |
| Mistral | `[TOOL_CALLS] [{...}]` |
| DeepSeek | XML + JSON mixed |
| GPT / Claude / Gemini | Closed-source, internal special tokens |

The system prompt also **renders tool descriptions** into a form the model understands (typically baked into the tokenizer's chat template).

### 4.3 Parser example: vLLM

In vLLM, `vllm/entrypoints/openai/tool_parsers/` holds one parser per model family. Specify it at startup:

```bash
vllm serve Qwen/Qwen2.5-7B-Instruct \
  --enable-auto-tool-choice \
  --tool-call-parser hermes
```

The parser does three things: detect the delimiter → accumulate content → JSON-parse and fill the field.

**Streaming is harder**: it has to run a state machine, emit deltas as tokens arrive, and pre-parse partial JSON for the client. Hundreds of lines of code per parser.

---

## 5. Integration approaches

In order of effort, smallest first:

### Option A: LiteLLM Proxy (recommended)

LiteLLM supports 100+ providers and **exposes both OpenAI and Anthropic-compatible endpoints**, doing protocol translation automatically.

`config.yaml`:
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

Connect CC:
```powershell
$env:ANTHROPIC_BASE_URL = "http://127.0.0.1:4000"
$env:ANTHROPIC_AUTH_TOKEN = "sk-anything"
$env:ANTHROPIC_MODEL = "claude-opus-4.7"
claude
```

Supported backend prefixes: `openai/`, `azure/`, `gemini/`, `bedrock/`, `vertex_ai/`, `ollama/`, `groq/`, `together_ai/`, `huggingface/`, etc.

**For your custom model**: expose an OpenAI-compatible endpoint and use `openai/your-model`, or implement LiteLLM's `CustomLLM` class.

### Option B: Custom model with OpenAI-compatible endpoint

Just put it behind a LiteLLM proxy — see Option A.

### Option C: Write an adapter from scratch

Use this when your model's protocol is unusual, or you want full control. The adapter is essentially an HTTP service that:

1. Accepts `POST /v1/messages`
2. Translates Anthropic-format messages / tools / system into your model's input
3. Calls your model
4. Translates the output (including tool calls) into an Anthropic-format SSE stream

Reference implementation: [`mock_server.py`](./mock_server.py) in this folder is a minimal demo (hardcoded to return a Bash tool call). Use it as a skeleton.

---

## 6. Anthropic ↔ OpenAI protocol mapping

Useful when configuring LiteLLM or writing your own translation layer:

| Anthropic | OpenAI | Notes |
|---|---|---|
| `system` top-level field | `messages[0].role="system"` | OpenAI puts system inside messages |
| `messages[].content` array (multi-block) | string / multimodal array | Anthropic is more expressive; needs flattening |
| `tool_use` block | `tool_calls[]` | Quite different field structure |
| `tool_result` block (role=user) | separate `role="tool"` message | Must be split out |
| `input_json_delta.partial_json` | `delta.tool_calls[].function.arguments` | Different streaming chunking |
| `stop_reason: "tool_use"` | `finish_reason: "tool_calls"` | |
| `stop_reason: "end_turn"` | `finish_reason: "stop"` | |
| `thinking` block | (no equivalent) | Drop, or stuff into `reasoning_content` |

---

## 7. Debugging and troubleshooting

### 7.1 Verifying CC actually connected to your service

`claude --debug`, look for these in the log:

- `globalEnv keys:` — whether shell env vars made it through
- `settingsEnv keys:` — what env is set in `~/.claude/settings.json`
- `[API:request]` — the actual request URL
- `is not a first-party Anthropic host` — this line appearing means CC is using your base URL

Most direct check: your service receives a `POST /v1/messages` request = routing is correct.

### 7.2 Common pitfalls

| Symptom | Cause |
|---|---|
| Set env var but CC doesn't connect | `settings.json` env has higher precedence and overrides shell |
| CC still returns real Claude answers | OAuth login was cached; `/logout` or delete `~/.claude/.credentials.json` |
| Tool call doesn't fire | `stop_reason` not set to `"tool_use"`; or `name` has wrong case |
| Tool argument parse fails | Concatenated `partial_json` is invalid JSON; check escaping |
| Stream "stalls" for many seconds | No `flush()`, or a reverse proxy is buffering |
| Long task disconnects mid-way | Gateway timeout; send `ping` heartbeats |
| `tool_search` warning | Auto-disabled for non-official hosts; functionally harmless |

### 7.3 Tool names must match exactly

CC's built-in tool names (case sensitive): `Bash`, `Read`, `Edit`, `Write`, `Grep`, `Glob`, `Agent`, `TaskCreate`, `WebFetch`, `WebSearch`, etc. Wrong `name` → CC reports "No such tool available".

---

## 8. Recommended path

1. **Step 1**: Use [`mock_server.py`](./mock_server.py) to validate the full pipeline — CC connects, tools fire
2. **Step 2**: Spin up LiteLLM proxy and verify the agent loop works with an OpenAI model
3. **Step 3**: Plug in your own model:
   - If it speaks OpenAI-compatible → just edit LiteLLM config
   - If protocol is special → implement `CustomLLM` or write your own adapter
4. **Step 4**: Tune — system prompt size, tool-call accuracy, streaming latency

---

## 9. References

- Anthropic Messages API docs: https://docs.anthropic.com/en/api/messages
- Anthropic SSE streaming docs: https://docs.anthropic.com/en/api/messages-streaming
- LiteLLM Proxy: https://docs.litellm.ai/docs/proxy/quick_start
- LiteLLM Anthropic endpoint: https://docs.litellm.ai/docs/anthropic_unified
- Claude Code settings: https://docs.claude.com/en/docs/claude-code/settings
- vLLM tool calling: https://docs.vllm.ai/en/latest/features/tool_calling.html
- Alternative proxies: claude-code-router, anthropic-proxy (search on GitHub)
