"""Scriptable stub upstream: OpenAI-compatible chat/completions + balance endpoints."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _sse(obj: dict) -> bytes:
    return b"data: " + json.dumps(obj).encode() + b"\n\n"


def _chunk(delta: dict, finish_reason: str | None = None,
           choices: list | None = None, **extra) -> dict:
    obj = {"id": "s", "object": "chat.completion.chunk", "created": 1, "model": "m"}
    obj.update(extra)
    obj["choices"] = choices if choices is not None else [
        {"index": 0, "delta": delta, "finish_reason": finish_reason}]
    return obj


class StubHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # silence request logging
        pass

    def _send(self, code: int, body, ctype: str = "application/json",
              headers: dict | None = None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(data)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.endswith("/auth/key"):
            return self._send(200, {"data": {"limit_remaining": 5.0}})
        if self.path.endswith("/user/balance"):
            return self._send(200, {"is_available": True, "balance_infos": [
                {"currency": "USD", "total_balance": "2.50"}]})
        if self.path.endswith("/models"):
            models = self.server.state.get("models", [])
            data = [dict(m, object="model") if isinstance(m, dict)
                    else {"id": m, "object": "model"} for m in models]
            return self._send(200, {"object": "list", "data": data})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        n = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        model = body.get("model")
        self.server.state["received"].append(body)
        action = self.server.state["behavior"].get(model, "ok")
        if action == "429":
            return self._send(429, {"error": {"message": "rate limited", "type": "rate_limit_error"}})
        if action == "parallel_429":
            # Mirrors LiteLLM's slot-based concurrency throttle: a useless
            # 5-hour Retry-After for a limit that frees in seconds.
            return self._send(
                429,
                {"error": {
                    "message": "Rate limit exceeded for api_key: demo. Limit type: "
                               "max_parallel_requests. Current limit: 4, Remaining: 0.",
                    "type": "throttling_error"}},
                headers={"retry-after": "18000"})
        if action == "403":
            return self._send(403, {"error": {"message": "forbidden", "type": "auth_error"}})
        if action == "err":
            return self._send(500, {"error": {"message": "boom"}})
        if action == "sse_reject_options":
            # Some OpenAI-compatible endpoints reject stream_options instead
            # of ignoring it; the gateway should retry once without it.
            if "stream_options" in body:
                return self._send(400, {"error": {"message": "stream_options unsupported",
                                                  "type": "bad_request"}})
            action = "sse"
        if action == "sse":
            payload = (
                b'data: {"id":"s","object":"chat.completion.chunk","choices":[{"index":0,'
                b'"delta":{"role":"assistant","content":"hi"}}]}\n\n'
                b'data: {"id":"s","object":"chat.completion.chunk","choices":[{"index":0,'
                b'"delta":{},"finish_reason":"stop"}]}\n\n'
                b"data: [DONE]\n\n"
            )
            return self._send(200, payload, ctype="text/event-stream")
        if action == "sse_cached_usage":
            payload = b"".join([
                _sse(_chunk({"role": "assistant", "content": "hi"})),
                _sse(_chunk({}, "stop")),
                _sse(_chunk({}, choices=[], usage={
                    "prompt_tokens": 100, "completion_tokens": 10,
                    "prompt_cache_hit_tokens": 80})),
                b"data: [DONE]\n\n",
            ])
            return self._send(200, payload, ctype="text/event-stream")
        if action == "sse_reported_cost":
            payload = b"".join([
                _sse(_chunk({"role": "assistant", "content": "hi"})),
                _sse(_chunk({}, "stop")),
                _sse(_chunk({}, choices=[], usage={"prompt_tokens": 100,
                                                   "completion_tokens": 50,
                                                   "cost": 0.0123456789})),
                b"data: [DONE]\n\n",
            ])
            return self._send(200, payload, ctype="text/event-stream")
        if action == "sse_after_finish":
            payload = b"".join([
                _sse(_chunk({"role": "assistant", "content": "hi"})),
                _sse(_chunk({}, "tool_calls")),
                _sse(_chunk({"content": "late"})),
                _sse(_chunk({"reasoning_content": "thinking"})),
                _sse(_chunk({"tool_calls": [{"index": 0, "id": "call_1",
                                              "type": "function",
                                              "function": {"name": "f",
                                                           "arguments": "{}"}}]})),
                _sse(_chunk({}, choices=[], usage={"prompt_tokens": 3,
                                                   "completion_tokens": 4})),
                b"data: [DONE]\n\n",
            ])
            return self._send(200, payload, ctype="text/event-stream")
        if action == "json_reported_cost":
            return self._send(200, {
                "id": "c", "object": "chat.completion",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": "hi"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50,
                          "cost": 0.0123456789},
            })
        if isinstance(action, str) and action.startswith("json_tool_call:"):
            tool_name = action.split(":", 1)[1]
            call_id = f"call_stub_{tool_name}"
            return self._send(200, {
                "id": "c", "object": "chat.completion",
                "choices": [{"index": 0, "finish_reason": "tool_calls",
                             "message": {
                                 "role": "assistant", "content": None,
                                 "tool_calls": [{
                                     "id": call_id, "type": "function",
                                     "function": {"name": tool_name,
                                                  "arguments": "{}"}}]}}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 7,
                          "total_tokens": 18},
            })
        return self._send(200, {
            "id": "c", "object": "chat.completion",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": f"hello from {model}"}}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
        })


class StubServer:
    def __init__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
        self.httpd.state = {"behavior": {}, "received": []}
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_port}/v1"

    def start(self):
        self.thread.start()

    def stop(self):
        self.httpd.shutdown()
        self.thread.join()
        self.httpd.server_close()
