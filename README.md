# Antigravity API Bridge

A streaming API bridge that connects external clients (Cursor, LibreChat, Continue.dev, Telegram bots, web interfaces, and automated scripts) with Google Cloud Code via the local Antigravity CLI (`agy`) engine and `antigravity-rotator`.

It provides an OpenAI-compatible HTTP interface along with native Antigravity agent endpoints, supporting two request paths: full `agy` agent sessions with workspace tools, and a direct HTTP/SSE path through `antigravity-rotator` (`http://127.0.0.1:8888`) for plain text and OpenAI Vision requests. Both modes use the local rotator for automatic Google account rotation and quota bypass.

---

## Architecture

```
                    [External Clients]
   (Cursor, LibreChat, Continue, Telegram Bots, Python/Node SDKs)
                              │
                              ▼ (HTTP / SSE)
        ┌───────────────────────────────────────────┐
        │   antigravity-api (:8000)                 │
        │   - /v1/chat/completions (OpenAI format)  │
        │   - /v1/models & /health                  │
        │   - /v1/agent/run & /v1/agent/stream      │
        │   - /v1/cleanup (Garbage Collector)       │
        │   - Direct HTTP/SSE path (Vision & text)  │
        │   - SSE token streaming in real-time      │
        │   - Session tracking & [API] prefixing    │
        │   - Interactive Swagger UI (/docs)        │
        └─────────┬─────────────────────────┬───────┘
                  │                         │
                  │ (Subprocess: agy)       │ (Direct HTTP / SSE)
                  │                         │ (Vision / direct: true)
                  ▼                         │
        ┌───────────────────┐               │
        │ Antigravity (agy) │               │
        └─────────┬─────────┘               │
                  │                         │
                  ▼ (CLOUD_CODE_URL=:8888)  ▼
        ┌───────────────────────────────────────────┐
        │   antigravity-rotator (:8888)             │
        │   - HTTP 429 quota interception           │
        │   - Transparent OAuth token rotation      │
        │   - Active stream session recovery        │
        └───────────────────────────────────────────┘
                              │
                              ▼
        ┌───────────────────────────────────────────┐
        │   Google Cloud Code Upstream              │
        └───────────────────────────────────────────┘
```

---

## Features

- **OpenAI Compatible**: Drop-in replacement for `/v1/chat/completions` and `/v1/models`. Works seamlessly with the official `openai` Python and Node.js SDKs, Cursor, Continue.dev, and LibreChat.
- **Direct Mode & Vision**: Supports OpenAI multimodal `image_url` requests and lightweight text completions (`"direct": true` or `X-Direct-Mode: true`) routed directly through `antigravity-rotator` without spawning an `agy` subprocess or creating `[API]` history entries.
- **Interactive Swagger Documentation**: Built-in interactive OpenAPI explorer available at `/docs` (Swagger UI) and `/redoc` (ReDoc) for testing endpoints directly in the browser.
- **Cross-Platform**: Full native support for macOS, Linux, and Windows with unified control scripts (`run.sh` and `run.bat`).
- **Low-Latency Streaming**: Token-by-token Server-Sent Events (SSE) streaming matching the OpenAI `chat.completion.chunk` specification.
- **Session Isolation and Titling**: Automatically prepends `[API] ` to new conversation prompts and patches Antigravity metadata across SQLite, protobuf, and annotations, keeping automated external sessions cleanly distinct from personal IDE history.
- **Stateful Multi-Turn Context**: Preserves conversation history across turns by passing `conversation_id` in request payloads or `X-Conversation-Id` headers.
- **Native Agent Endpoints**: Direct access to full Antigravity engine capabilities via `/v1/agent/run` and `/v1/agent/stream`, including workspace path isolation (`cwd`), reasoning effort levels (`low`, `medium`, `high`, `xhigh`, `max`), and execution modes (`accept-edits`, `auto`, `plan`).
- **Garbage Collection Endpoint**: Dedicated `/v1/cleanup` endpoint to purge temporary `[API]` test sessions and free disk and database storage while strictly protecting user personal dialogues.
- **Rotator Detection**: Automatically probes `http://127.0.0.1:8888` on startup and per-request; injects `CLOUD_CODE_URL` into `agy` subprocesses when active.
- **Process Safety**: Gracefully terminates orphaned `agy` child processes (`SIGTERM`/`SIGKILL` on Unix, `taskkill /F /T` on Windows) if a client disconnects mid-stream.
- **Model-Effort Conflict Resolution**: Automatically resolves suffixed model IDs and reasoning efforts (`low`, `medium`, `high`, `xhigh`, `max`) — e.g. mapping `gemini-4-neon-xhigh` + `effort: low` to `gemini-4-neon-low`, `gemini-4-hydrogen-high` + `effort: xhigh` to `gemini-4-hydrogen-xhigh`, and safely omitting `--effort` for fixed-budget Orchestrator models (`gemini-pro-orchestrator-neon`, `gemini-pro-orchestrator-g1-pro`).

---

## Prerequisites

- macOS, Linux, or Windows 10/11
- Python 3.9+ (Python 3.10+ recommended)
- `agy` CLI installed and authenticated (`agy auth login` or signed in via Antigravity IDE)
- (Optional) `antigravity-rotator` running on `http://127.0.0.1:8888` for multi-account token rotation

> **Note on Authentication**: External API clients do not need to provide Google API keys or credentials. The API bridge delegates execution to the local `agy` process, which uses your local authenticated session (or the multi-account pool managed by `antigravity-rotator`). Any arbitrary string (e.g., `api_key="not-needed"`) can be passed to OpenAI SDKs or HTTP headers.

---

## Quick Start

The repository includes management scripts that automatically handle `.venv` initialization, pip package installation, process control, and log streaming.

### macOS & Linux (`run.sh`)

```bash
# Start the API server in background (daemon mode)
./run.sh start

# Check process status and upstream rotator health
./run.sh status

# Follow real-time server logs
./run.sh logs

# Run in foreground with auto-reload (development mode)
./run.sh dev

# Clean up all temporary [API] conversations from history
./run.sh cleanup

# Restart the background daemon
./run.sh restart

# Stop the server and free port 8000
./run.sh stop
```

### Windows (`run.bat`)

```cmd
:: Start the API server in background (via PowerShell Win32_Process)
run.bat start

:: Check process status and upstream rotator health
run.bat status

:: Follow real-time server logs
run.bat logs

:: Run in foreground with auto-reload (development mode)
run.bat dev

:: Clean up all temporary [API] conversations from history
run.bat cleanup

:: Restart the background daemon
run.bat restart

:: Stop the server and free port 8000
run.bat stop
```

---

## Interactive API Documentation (Swagger & ReDoc)

FastAPI automatically generates an interactive OpenAPI 3.1 schema for all endpoints and Pydantic models. Once the server is running, you can explore, test, and debug the API directly in your browser:

- **Swagger UI (Interactive API Explorer)**:
  [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs)
  Provides a live interface where you can click **Try it out**, enter custom JSON payloads, and execute live requests with formatted responses and streaming outputs.

- **ReDoc (Technical API Reference)**:
  [http://127.0.0.1:8000/redoc](http://127.0.0.1:8000/redoc)
  A clean, responsive documentation reader ideal for API inspection and integration guides.

- **OpenAPI Schema (Raw JSON)**:
  [http://127.0.0.1:8000/openapi.json](http://127.0.0.1:8000/openapi.json)

---

## Configuration

Settings can be customized via the `.env` file in the project root:

| Variable | Default | Description |
|---|---|---|
| `HOST` | `127.0.0.1` | Network interface to bind |
| `PORT` | `8000` | Port for the FastAPI server |
| `AGY_PATH` | `agy` | Path or executable name for the Antigravity CLI binary |
| `ROTATOR_URL` | `http://127.0.0.1:8888` | Upstream rotator address (leave empty to disable) |
| `SAFE_MODE` | `true` | `true` enforces `--sandbox`; `false` enables `--dangerously-skip-permissions` |
| `DEFAULT_MODEL` | `gemini-4-hydrogen-high` | Fallback model if not requested by client |
| `DEFAULT_DIRECT_MODE` | `false` | `true` routes all `/v1/chat/completions` requests via direct mode by default unless `direct: false` is passed |
| `DIRECT_MODE_MODEL` | `gemini-4-hydrogen-sonar` | Default direct Cloud Code model when an `agy`-only slug is requested |
| `DIRECT_MODE_TIMEOUT` | `120` | HTTP timeout in seconds for direct upstream requests |
| `DIRECT_MODE_MAX_IMAGE_MB` | `20` | Maximum allowed decoded image size in MB |
| `API_SESSION_PREFIX` | `[API] ` | Prefix added to first prompt turn for session titling |
| `LOG_FILE` | `api.log` | Rotating log file path |
| `LOG_MAX_BYTES` | `5242880` | Maximum log size before rotation (5 MB) |
| `LOG_BACKUP_COUNT` | `2` | Number of rotated backup logs to retain |

---

## API Usage and Examples

### 1. Health and Upstream Check

```bash
curl -s http://127.0.0.1:8000/health
```

Example response:
```json
{
  "status": "ok",
  "version": "0.1.0",
  "rotator_online": true,
  "rotator_url": "http://127.0.0.1:8888",
  "safe_mode": true,
  "default_model": "gemini-4-hydrogen-high",
  "default_direct_mode": false,
  "direct_mode_model": "gemini-4-hydrogen-sonar"
}
```

### 2. Available Models Catalog

```bash
# Cached model list (auto-loaded from `agy models` on startup)
curl -s http://127.0.0.1:8000/v1/models

# Force refresh from `agy models` without restarting the server
curl -s "http://127.0.0.1:8000/v1/models?refresh=true"
```

Example response (excerpt):
```json
{
  "object": "list",
  "data": [
    {"id": "gemini-4-neon-high", "object": "model", "created": 1793780000, "owned_by": "antigravity"},
    {"id": "gemini-4-neon-xhigh", "object": "model", "created": 1793780000, "owned_by": "antigravity"},
    {"id": "gemini-4-hydrogen-high", "object": "model", "created": 1793780000, "owned_by": "antigravity"},
    {"id": "gemini-4-hydrogen-xhigh", "object": "model", "created": 1793780000, "owned_by": "antigravity"},
    {"id": "gemini-pro-orchestrator-neon", "object": "model", "created": 1793780000, "owned_by": "antigravity"},
    {"id": "gemini-pro-orchestrator-g1-pro", "object": "model", "created": 1793780000, "owned_by": "antigravity"},
    {"id": "claude-opus-5-5-high", "object": "model", "created": 1793780000, "owned_by": "antigravity"},
    {"id": "claude-sonnet-5-5-high", "object": "model", "created": 1793780000, "owned_by": "antigravity"},
    {"id": "gemini-3.8-flash-high", "object": "model", "created": 1793780000, "owned_by": "antigravity"}
  ]
}
```

### 3. Streaming Chat Completion (OpenAI SSE)

```bash
curl -N http://127.0.0.1:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gemini-4-hydrogen-low",
    "stream": true,
    "messages": [
      {"role": "user", "content": "Count from 1 to 5."}
    ]
  }'
```

Output:
```
data: {"id": "chatcmpl-...", "object": "chat.completion.chunk", "created": ..., "model": "gemini-4-hydrogen-low", "choices": [{"index": 0, "delta": {"content": ""}, "finish_reason": null}]}

data: {"id": "chatcmpl-...", "object": "chat.completion.chunk", "created": ..., "model": "gemini-4-hydrogen-low", "choices": [{"index": 0, "delta": {"content": "1, 2, 3, 4, 5"}, "finish_reason": null}]}

data: {"id": "chatcmpl-...", "object": "chat.completion.chunk", "created": ..., "model": "gemini-4-hydrogen-low", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 11344, "completion_tokens": 8, "total_tokens": 11352}}

data: [DONE]
```

### 4. Multi-Turn Session Retention

```bash
# Turn 1: Initial query returns conversation_id
curl -s http://127.0.0.1:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "messages": [{"role": "user", "content": "My name is Alex. Remember this."}]
  }'

# Turn 2: Continue conversation by passing conversation_id
curl -s http://127.0.0.1:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "conversation_id": "<CONVERSATION_ID_FROM_STEP_1>",
    "messages": [{"role": "user", "content": "What is my name?"}]
  }'
```

### 5. Native Agent Execution

```bash
curl -s http://127.0.0.1:8000/v1/agent/run \
  -H "Content-Type: application/json" \
  -d '{
    "prompt": "List the last 3 git commits in the current directory.",
    "mode": "auto",
    "effort": "low",
    "cwd": "/Users/eleck/PycharmProjects/antigravity-api"
  }'
```

### 6. Direct Mode and Vision

`/v1/chat/completions` supports two execution modes: the `agy` CLI agent for workspace tasks and stateful sessions, and a direct HTTP/SSE path through `antigravity-rotator` for stateless text or image requests without `agy` overhead. Image requests route through the direct path automatically. Text-only requests follow `DEFAULT_DIRECT_MODE` (`false` by default) and can override it per request via `"direct": true`/`false` or the `X-Direct-Mode` header.

```bash
# Direct text request without spawning agy
curl -s http://127.0.0.1:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gemini-4-hydrogen-low",
    "direct": true,
    "messages": [{"role": "user", "content": "Explain HTTP 429 in one sentence."}]
  }'

# Direct Vision request with base64 or http(s) image_url
curl -s http://127.0.0.1:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gemini-4-hydrogen-high",
    "messages": [
      {
        "role": "user",
        "content": [
          {"type": "text", "text": "Describe what is shown on this image."},
          {"type": "image_url", "image_url": {"url": "data:image/png;base64,<BASE64_PNG>"}}
        ]
      }
    ]
  }'
```

### 7. Session Cleanup & Garbage Collection

Purge temporary API sessions while preserving personal user conversations:

```bash
# Clean all temporary [API] sessions
curl -s -X POST http://127.0.0.1:8000/v1/cleanup \
  -H "Content-Type: application/json" \
  -d '{"only_api": true}'

# Delete a specific conversation by ID
curl -s -X DELETE http://127.0.0.1:8000/v1/conversations/<conversation_id>
```

---

## Client Integration Examples

### Official Python OpenAI SDK

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8000/v1",
    api_key="not-needed",
)

# Streaming completion
stream = client.chat.completions.create(
    model="gemini-4-hydrogen-high",
    messages=[{"role": "user", "content": "Count from 1 to 5."}],
    stream=True,
)

for chunk in stream:
    content = chunk.choices[0].delta.content or ""
    print(content, end="", flush=True)
print()
```

### Cursor / Continue.dev Configuration

Configure your IDE extension with the following settings:
- **Provider**: OpenAI Compatible
- **Base URL**: `http://127.0.0.1:8000/v1`
- **API Key**: `any-string`
- **Model**: `gemini-4-hydrogen-high` (or `gemini-4-neon-high` / `gemini-4-neon-xhigh` / `gemini-pro-orchestrator-neon`)

---

## Project Structure

```
antigravity-api/
├── .env                  # Active environment variables
├── .env.example          # Template environment file
├── .gitignore            # Git ignore definitions
├── README.md             # Project documentation (English)
├── requirements.txt      # Python dependencies
├── run.sh                # Unix management script (macOS / Linux)
├── run.bat               # Windows launcher script (PowerShell & cmd)
└── app/
    ├── __init__.py       # Package version definition
    ├── config.py         # Pydantic settings & rotator health checker
    ├── logging_config.py # Rotating file logger with noise filtering
    ├── main.py           # FastAPI application, CORS & Windows Proactor setup
    ├── bridge.py         # Subprocess manager for agy CLI (streaming & titling)
    ├── vision.py         # Direct HTTP/SSE multimodal and text client via rotator
    ├── models.py         # Pydantic schemas (OpenAI compatibility & agent types)
    ├── routes/
    │   ├── __init__.py
    │   ├── chat.py       # POST /v1/chat/completions
    │   ├── agent.py      # POST /v1/agent/run & POST /v1/agent/stream
    │   └── system.py     # GET /health, GET /v1/models, POST /v1/cleanup
    └── utils/
        ├── __init__.py
        └── sse.py        # SSE & OpenAI chunk formatting helpers
```
