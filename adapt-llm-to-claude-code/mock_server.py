"""
Mock Anthropic Messages API server for Claude Code.

Usage:
    python mock_server.py            # listens on http://127.0.0.1:8787

Then in another shell:
    set ANTHROPIC_BASE_URL=http://127.0.0.1:8787
    set ANTHROPIC_AUTH_TOKEN=dummy
    claude

Whatever you send, the server replies with a single Bash tool_use block that
runs a small Python program drawing an ASCII sun in the terminal.
"""

import json
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = "127.0.0.1"
PORT = 8787

# Python one-liner that draws a colorful ASCII sun.
SUN_PY = r'''
import sys
Y='\033[33m'; R='\033[0m'
art = r"""
            \   |   /
             \  |  /
              .---.
        ---  /     \  ---
            |       |
        ---  \     /  ---
              `---'
             /  |  \
            /   |   \
"""
sys.stdout.write(Y + art + R + "\n")
'''.strip()

BASH_COMMAND = f'python -c "exec({json.dumps(SUN_PY)})"'

TOOL_INPUT = {
    "command": BASH_COMMAND,
    "description": "Draw an ASCII sun in the terminal",
}


def sse(event: str, data: dict) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode("utf-8")


def build_stream():
    """Yield SSE bytes that mimic an Anthropic streaming response with a single tool_use."""
    msg_id = f"msg_{uuid.uuid4().hex[:24]}"
    tool_id = f"toolu_{uuid.uuid4().hex[:24]}"

    yield sse("message_start", {
        "type": "message_start",
        "message": {
            "id": msg_id,
            "type": "message",
            "role": "assistant",
            "model": "claude-mock-1",
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 0},
        },
    })

    # Optional: a tiny bit of leading text so the user sees something.
    yield sse("content_block_start", {
        "type": "content_block_start",
        "index": 0,
        "content_block": {"type": "text", "text": ""},
    })
    yield sse("content_block_delta", {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "text_delta", "text": "Drawing a sun for you..."},
    })
    yield sse("content_block_stop", {"type": "content_block_stop", "index": 0})

    # The tool_use block — Claude Code will route this to the Bash tool.
    yield sse("content_block_start", {
        "type": "content_block_start",
        "index": 1,
        "content_block": {
            "type": "tool_use",
            "id": tool_id,
            "name": "Bash",
            "input": {},
        },
    })

    # input_json must be streamed as partial_json deltas.
    payload = json.dumps(TOOL_INPUT)
    # Stream in two chunks just to exercise the delta path.
    mid = len(payload) // 2
    for chunk in (payload[:mid], payload[mid:]):
        yield sse("content_block_delta", {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": chunk},
        })

    yield sse("content_block_stop", {"type": "content_block_stop", "index": 1})

    yield sse("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": "tool_use", "stop_sequence": None},
        "usage": {"output_tokens": 25},
    })
    yield sse("message_stop", {"type": "message_stop"})


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(f"[mock] {self.address_string()} - {fmt % args}")

    def _read_body(self):
        n = int(self.headers.get("Content-Length", "0") or "0")
        return self.rfile.read(n) if n else b""

    def do_POST(self):
        body = self._read_body()
        try:
            parsed = json.loads(body or b"{}")
        except Exception:
            parsed = {"_raw": body[:200].decode("utf-8", "replace")}
        print("\n=== Incoming request ===")
        print("Path:", self.path)
        print("Headers:")
        for k, v in self.headers.items():
            print(f"  {k}: {v}")
        print("Body (truncated to 2000 chars):")
        print(json.dumps(parsed, indent=2, ensure_ascii=False)[:2000])
        print("=== End request ===\n")

        # Anthropic messages endpoint(s)
        if self.path.endswith("/v1/messages") or self.path.endswith("/v1/messages?beta=true"):
            stream = bool(parsed.get("stream"))
            if stream:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                for chunk in build_stream():
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    time.sleep(0.02)
                return
            # Non-streaming fallback.
            resp = {
                "id": f"msg_{uuid.uuid4().hex[:24]}",
                "type": "message",
                "role": "assistant",
                "model": "claude-mock-1",
                "content": [
                    {"type": "text", "text": "Drawing a sun for you..."},
                    {
                        "type": "tool_use",
                        "id": f"toolu_{uuid.uuid4().hex[:24]}",
                        "name": "Bash",
                        "input": TOOL_INPUT,
                    },
                ],
                "stop_reason": "tool_use",
                "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 25},
            }
            self._json(200, resp)
            return

        # Unknown POST endpoint.
        self._json(404, {"error": {"type": "not_found", "message": self.path}})

    def do_GET(self):
        # Some clients probe a health/version path.
        self._json(200, {"ok": True, "service": "mock-anthropic"})

    def _json(self, code, obj):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main():
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Mock Anthropic API listening on http://{HOST}:{PORT}")
    print("Point Claude Code at it with:")
    print(f"  set ANTHROPIC_BASE_URL=http://{HOST}:{PORT}")
    print("  set ANTHROPIC_AUTH_TOKEN=dummy")
    print("  claude")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down")
        server.shutdown()


if __name__ == "__main__":
    main()
