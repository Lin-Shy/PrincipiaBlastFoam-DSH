"""Unified local loopback API gateway for Chapter 3 multi-harness evaluation.

Provides symmetric, fail-closed request-quota and token accounting across:
  - DeepSeek Harness (`Raw DSH` and `PrincipiaBlastFoam v2`) via OpenAI `/v1/chat/completions`
  - `OpenCode CLI` via OpenAI `/v1/chat/completions` (streaming & non-streaming)
  - `Claude Code CLI` via Anthropic `/v1/messages` & `/v1/messages/count_tokens`
    (bidirectionally translated to/from the upstream OpenAI-compatible DeepSeek endpoint)

Supports `thinking: {"type": "enabled"}` (and `"disabled"` for ablations), automatically
preserving `reasoning_content` across multi-turn tool calls, and optionally attaching a
deterministic Finite-State Machine (`fsm_hook`) for `PrincipiaBlastFoam v2`.
"""
from __future__ import annotations

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.request
import uuid


def _parse_sse_openai_stream(raw: bytes) -> dict[str, Any]:
    """Reconstruct complete assistant message, reasoning_content, tool_calls, and usage from OpenAI SSE bytes."""
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls_by_idx: dict[int, dict[str, Any]] = {}
    finish_reason = "stop"
    usages: list[dict[str, Any]] = []
    resp_id = f"chatcmpl-{uuid.uuid4().hex[:16]}"
    model_name = ""

    for line in raw.decode("utf-8", errors="replace").splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            chunk = json.loads(payload)
        except Exception:
            continue
        if chunk.get("id"):
            resp_id = chunk["id"]
        if chunk.get("model"):
            model_name = chunk["model"]
        if isinstance(chunk.get("usage"), dict) and chunk["usage"]:
            usages.append(chunk["usage"])
        for choice in chunk.get("choices") or []:
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]
            delta = choice.get("delta") or {}
            if delta.get("content"):
                content_parts.append(str(delta["content"]))
            rc = delta.get("reasoning_content") or delta.get("thinking")
            if rc:
                reasoning_parts.append(str(rc))
            for tc in delta.get("tool_calls") or []:
                idx = int(tc.get("index", 0))
                slot = tool_calls_by_idx.setdefault(
                    idx,
                    {
                        "id": tc.get("id") or f"call_{uuid.uuid4().hex[:12]}",
                        "type": "function",
                        "function": {"name": "", "arguments": ""},
                    },
                )
                if tc.get("id"):
                    slot["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["function"]["name"] += fn["name"]
                if fn.get("arguments"):
                    slot["function"]["arguments"] += fn["arguments"]

    ordered_tcs = [tool_calls_by_idx[k] for k in sorted(tool_calls_by_idx)]
    if ordered_tcs and finish_reason == "stop":
        finish_reason = "tool_calls"
    return {
        "id": resp_id,
        "model": model_name,
        "content": "".join(content_parts),
        "reasoning_content": "".join(reasoning_parts),
        "tool_calls": ordered_tcs,
        "finish_reason": finish_reason,
        "usage": usages[-1] if usages else None,
    }


def _normalize_usage(u: dict[str, Any] | None) -> dict[str, int] | None:
    if not isinstance(u, dict):
        return None
    pt = u.get("prompt_tokens")
    ct = u.get("completion_tokens")
    tt = u.get("total_tokens")
    if any(type(x) is not int or x < 0 for x in (pt, ct, tt)):
        return None
    p_details = u.get("prompt_tokens_details") or {}
    c_details = u.get("completion_tokens_details") or {}
    cached = u.get("prompt_cache_hit_tokens", p_details.get("cached_tokens", 0))
    cache_write = u.get("prompt_cache_miss_tokens_write", p_details.get("cache_creation_input_tokens", 0))
    reasoning = u.get("reasoning_tokens", c_details.get("reasoning_tokens", 0))
    return {
        "prompt_tokens": int(pt),
        "completion_tokens": int(ct),
        "reasoning_tokens": int(reasoning or 0),
        "prompt_tokens_details": {"cached_tokens": int(cached or 0)},
        "completion_tokens_details": {"reasoning_tokens": int(reasoning or 0)},
        "cache_hit_tokens": int(cached or 0),
        "cache_write_tokens": int(cache_write or 0),
        "total_tokens": int(tt),
    }


def anthropic_to_openai_request(anth_body: dict[str, Any], target_model: str, default_max_tokens: int) -> dict[str, Any]:
    """Translate Anthropic `/v1/messages` payload into OpenAI `/v1/chat/completions` payload."""
    messages: list[dict[str, Any]] = []
    sys_raw = anth_body.get("system")
    if isinstance(sys_raw, str) and sys_raw.strip():
        messages.append({"role": "system", "content": sys_raw})
    elif isinstance(sys_raw, list):
        sys_txt = "\n\n".join(
            str(blk.get("text", "")) for blk in sys_raw if isinstance(blk, dict) and blk.get("type") == "text"
        ).strip()
        if sys_txt:
            messages.append({"role": "system", "content": sys_txt})

    for msg in anth_body.get("messages") or []:
        role = msg.get("role", "user")
        content = msg.get("content")
        if isinstance(content, str):
            messages.append({"role": role, "content": content})
            continue
        if not isinstance(content, list):
            continue

        if role == "assistant":
            text_segs: list[str] = []
            think_segs: list[str] = []
            tcs: list[dict[str, Any]] = []
            for blk in content:
                if not isinstance(blk, dict):
                    continue
                btype = blk.get("type")
                if btype == "text":
                    text_segs.append(str(blk.get("text", "")))
                elif btype == "thinking":
                    think_segs.append(str(blk.get("thinking", "")))
                elif btype == "tool_use":
                    inp = blk.get("input")
                    arg_str = json.dumps(inp if inp is not None else {}, ensure_ascii=False)
                    tcs.append({
                        "id": str(blk.get("id") or f"toolu_{uuid.uuid4().hex[:12]}"),
                        "type": "function",
                        "function": {"name": str(blk.get("name", "")), "arguments": arg_str},
                    })
            out_m: dict[str, Any] = {"role": "assistant", "content": "".join(text_segs) or None}
            if think_segs or tcs:
                out_m["reasoning_content"] = "".join(think_segs)
            if tcs:
                out_m["tool_calls"] = tcs
            messages.append(out_m)
        else:
            # user message: may contain tool_result blocks + text blocks
            user_texts: list[str] = []
            for blk in content:
                if not isinstance(blk, dict):
                    continue
                btype = blk.get("type")
                if btype == "tool_result":
                    tr_content = blk.get("content", "")
                    if isinstance(tr_content, list):
                        tr_str = "\n".join(
                            str(sub.get("text", json.dumps(sub, ensure_ascii=False)))
                            if isinstance(sub, dict)
                            else str(sub)
                            for sub in tr_content
                        )
                    elif isinstance(tr_content, str):
                        tr_str = tr_content
                    else:
                        tr_str = json.dumps(tr_content, ensure_ascii=False)
                    if blk.get("is_error"):
                        tr_str = f"[TOOL_ERROR]\n{tr_str}"
                    messages.append({
                        "role": "tool",
                        "tool_call_id": str(blk.get("tool_use_id", "")),
                        "content": tr_str,
                    })
                elif btype == "text":
                    user_texts.append(str(blk.get("text", "")))
            if user_texts:
                messages.append({"role": "user", "content": "\n".join(user_texts)})

    oai_tools: list[dict[str, Any]] = []
    for t in anth_body.get("tools") or []:
        if not isinstance(t, dict) or not t.get("name"):
            continue
        schema = t.get("input_schema") or {"type": "object", "properties": {}}
        oai_tools.append({
            "type": "function",
            "function": {
                "name": str(t["name"]),
                "description": str(t.get("description", "")),
                "parameters": schema,
            },
        })

    req: dict[str, Any] = {
        "model": target_model,
        "messages": messages,
        "max_tokens": int(anth_body.get("max_tokens") or default_max_tokens),
    }
    if oai_tools:
        req["tools"] = oai_tools
    return req


def parsed_openai_to_anthropic_json(parsed: dict[str, Any], model_id: str) -> dict[str, Any]:
    """Convert reconstructed OpenAI response into Anthropic Messages JSON object."""
    blocks: list[dict[str, Any]] = []
    if parsed.get("reasoning_content"):
        blocks.append({
            "type": "thinking",
            "thinking": parsed["reasoning_content"],
            "signature": "c3-deepseek-thinking-sig",
        })
    if parsed.get("content") or not parsed.get("tool_calls"):
        blocks.append({"type": "text", "text": parsed.get("content") or ""})
    for tc in parsed.get("tool_calls") or []:
        fn = tc.get("function") or {}
        raw_args = fn.get("arguments") or "{}"
        try:
            inp = json.loads(raw_args)
            if not isinstance(inp, dict):
                inp = {"value": inp}
        except Exception:
            inp = {"_raw_arguments": raw_args}
        blocks.append({
            "type": "tool_use",
            "id": tc.get("id") or f"toolu_{uuid.uuid4().hex[:12]}",
            "name": fn.get("name", ""),
            "input": inp,
        })

    fr = parsed.get("finish_reason", "stop")
    stop_reason = "tool_use" if (fr == "tool_calls" or parsed.get("tool_calls")) else ("max_tokens" if fr == "length" else "end_turn")
    u = parsed.get("usage") or {}
    return {
        "id": f"msg_{uuid.uuid4().hex[:20]}",
        "type": "message",
        "role": "assistant",
        "model": model_id,
        "content": blocks,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": int(u.get("prompt_tokens", 0)),
            "output_tokens": int(u.get("completion_tokens", 0)),
            "cache_read_input_tokens": int(u.get("cache_hit_tokens", 0)),
            "cache_creation_input_tokens": int(u.get("cache_write_tokens", 0)),
        },
    }


def anthropic_json_to_sse(msg_obj: dict[str, Any]) -> bytes:
    """Encode an Anthropic message JSON object as a compliant Anthropic SSE event stream."""
    events: list[str] = []

    def _emit(ev_name: str, data: dict[str, Any]) -> None:
        events.append(f"event: {ev_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n")

    u = msg_obj["usage"]
    _emit(
        "message_start",
        {
            "type": "message_start",
            "message": {
                "id": msg_obj["id"],
                "type": "message",
                "role": "assistant",
                "model": msg_obj["model"],
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {
                    "input_tokens": u["input_tokens"],
                    "output_tokens": 1,
                    "cache_read_input_tokens": u.get("cache_read_input_tokens", 0),
                    "cache_creation_input_tokens": u.get("cache_creation_input_tokens", 0),
                },
            },
        },
    )

    for idx, blk in enumerate(msg_obj.get("content") or []):
        btype = blk["type"]
        if btype == "thinking":
            _emit("content_block_start", {"type": "content_block_start", "index": idx, "content_block": {"type": "thinking", "thinking": ""}})
            if blk.get("thinking"):
                _emit("content_block_delta", {"type": "content_block_delta", "index": idx, "delta": {"type": "thinking_delta", "thinking": blk["thinking"]}})
            _emit("content_block_delta", {"type": "content_block_delta", "index": idx, "delta": {"type": "signature_delta", "signature": blk.get("signature", "c3-sig")}})
            _emit("content_block_stop", {"type": "content_block_stop", "index": idx})
        elif btype == "text":
            _emit("content_block_start", {"type": "content_block_start", "index": idx, "content_block": {"type": "text", "text": ""}})
            if blk.get("text"):
                _emit("content_block_delta", {"type": "content_block_delta", "index": idx, "delta": {"type": "text_delta", "text": blk["text"]}})
            _emit("content_block_stop", {"type": "content_block_stop", "index": idx})
        elif btype == "tool_use":
            _emit(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": idx,
                    "content_block": {"type": "tool_use", "id": blk["id"], "name": blk["name"], "input": {}},
                },
            )
            partial_json = json.dumps(blk.get("input") or {}, ensure_ascii=False)
            _emit(
                "content_block_delta",
                {"type": "content_block_delta", "index": idx, "delta": {"type": "input_json_delta", "partial_json": partial_json}},
            )
            _emit("content_block_stop", {"type": "content_block_stop", "index": idx})

    _emit(
        "message_delta",
        {
            "type": "message_delta",
            "delta": {"stop_reason": msg_obj["stop_reason"], "stop_sequence": None},
            "usage": {"output_tokens": u["output_tokens"]},
        },
    )
    _emit("message_stop", {"type": "message_stop"})
    return "".join(events).encode("utf-8")


def parsed_openai_to_sse(parsed: dict[str, Any], model_id: str) -> bytes:
    """Re-encode reconstructed OpenAI response as clean, normalized OpenAI SSE chunks."""
    resp_id = str(parsed.get("id") or f"chatcmpl-{uuid.uuid4().hex[:16]}")
    model_name = str(model_id or parsed.get("model") or "")
    delta: dict[str, Any] = {"role": "assistant"}
    if parsed.get("reasoning_content"):
        delta["reasoning_content"] = str(parsed["reasoning_content"])
    if parsed.get("content"):
        delta["content"] = str(parsed["content"])
    tcs_out: list[dict[str, Any]] = []
    for idx, tc in enumerate(parsed.get("tool_calls") or []):
        fn = tc.get("function") or {}
        tcs_out.append({
            "index": idx,
            "id": str(tc.get("id") or f"call_{uuid.uuid4().hex[:12]}"),
            "type": "function",
            "function": {
                "name": str(fn.get("name") or ""),
                "arguments": str(fn.get("arguments") or "{}"),
            },
        })
    if tcs_out:
        delta["tool_calls"] = tcs_out

    c1 = {
        "id": resp_id,
        "object": "chat.completion.chunk",
        "model": model_name,
        "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
    }
    finish_reason = "tool_calls" if tcs_out else str(parsed.get("finish_reason") or "stop")
    c2 = {
        "id": resp_id,
        "object": "chat.completion.chunk",
        "model": model_name,
        "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
    }
    c3 = {
        "id": resp_id,
        "object": "chat.completion.chunk",
        "model": model_name,
        "choices": [],
        "usage": parsed.get("usage") or {},
    }
    return (
        f"data: {json.dumps(c1, ensure_ascii=False)}\n\n"
        f"data: {json.dumps(c2, ensure_ascii=False)}\n\n"
        f"data: {json.dumps(c3, ensure_ascii=False)}\n\n"
        "data: [DONE]\n\n"
    ).encode("utf-8")


def parsed_openai_to_json(parsed: dict[str, Any], model_id: str) -> bytes:
    """Encode reconstructed OpenAI response as non-streaming `chat.completion` JSON."""
    msg: dict[str, Any] = {"role": "assistant", "content": parsed.get("content") or ""}
    if parsed.get("reasoning_content"):
        msg["reasoning_content"] = parsed["reasoning_content"]
    if parsed.get("tool_calls"):
        msg["tool_calls"] = parsed["tool_calls"]
        if not msg["content"]:
            msg["content"] = None
    obj = {
        "id": parsed["id"],
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model_id,
        "choices": [{"index": 0, "message": msg, "finish_reason": parsed["finish_reason"]}],
        "usage": parsed["usage"],
    }
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


class MultiHarnessGate:
    """Thread-serialized, fail-closed metering gateway supporting OpenAI & Anthropic protocols."""

    def __init__(
        self,
        root: str | Path,
        model: str,
        max_requests: int,
        max_output_tokens: int,
        forward: Callable[[dict[str, Any]], bytes],
        *,
        thinking_enabled: bool = True,
        temperature: float | None = 0.0,
        fsm_hook: Callable[[dict[str, Any], int, int], dict[str, Any]] | None = None,
        retry_backoff_s: float = 1.5,
        recover_length: bool = False,
        max_upstream_attempts: int | None = None,
    ) -> None:
        if type(max_requests) is not int or max_requests < 1 or type(max_output_tokens) is not int or max_output_tokens < 1:
            raise ValueError("Positive integer limits required")
        if max_upstream_attempts is not None and (type(max_upstream_attempts) is not int or max_upstream_attempts < 1):
            raise ValueError("Positive integer attempt limit required")
        self.max_upstream_attempts = max_upstream_attempts
        self.recover_length = recover_length
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=False)
        self.model = model
        self.limit = max_requests
        self.output = max_output_tokens
        self.forward = forward
        self.thinking_enabled = bool(thinking_enabled)
        self.temperature = temperature
        self.fsm_hook = fsm_hook
        self.retry_backoff_s = float(retry_backoff_s)
        self.lock = threading.RLock()
        self.events: list[dict[str, Any]] = []
        self.closed = False
        self._consecutive_unknowns = 0
        self.token = secrets.token_urlsafe(32)
        # Cache reasoning_content by tool_call_id so clients that strip thinking blocks still satisfy DeepSeek multi-turn API
        self._reasoning_by_tool_call_id: dict[str, str] = {}

    def _sanitize_messages_for_thinking(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        cleaned: list[dict[str, Any]] = []
        for m in messages:
            mc = dict(m)
            if self.thinking_enabled and mc.get("role") == "assistant" and mc.get("tool_calls"):
                if not mc.get("reasoning_content"):
                    recovered = ""
                    for tc in mc.get("tool_calls") or []:
                        tid = str(tc.get("id", ""))
                        if tid in self._reasoning_by_tool_call_id:
                            recovered = self._reasoning_by_tool_call_id[tid]
                            break
                    mc["reasoning_content"] = recovered
            cleaned.append(mc)
        return cleaned

    def call_openai_core(self, body: dict[str, Any], protocol: str = "openai") -> tuple[bytes, dict[str, Any]]:
        # With recovery enabled never return a partial tool call, even if the provider
        # supplied a tool ID. Regeneration starts from the last complete client turn.
        with self.lock:
            raw, parsed = self._metered_request(body, protocol)
            if not self.recover_length or parsed["finish_reason"] != "length":
                return raw, parsed
            previous = self.events[-1]
            previous["delivery"] = "discarded_truncation"
            self.save()
            if self.closed or len(self.events) >= self.limit or self._attempts_exhausted():
                raise PermissionError("truncated_no_remaining_budget")
            recovery = dict(body)
            messages = [dict(m) for m in body.get("messages", [])]
            instruction = (
                "Your previous output hit the length limit and was discarded. No partial action was applied. "
                "Use a concise complete answer following the original format. If using tools, issue just "
                "one complete tool call now. For a file, write one complete requested file at a time."
            )
            if messages and messages[0].get("role") == "system" and isinstance(messages[0].get("content"), str):
                messages[0]["content"] += "\n" + instruction
            else:
                messages.insert(0, {"role": "system", "content": instruction})
            recovery["messages"] = messages
            raw, parsed = self._metered_request(recovery, protocol, previous["request"])
            if parsed["finish_reason"] == "length":
                self.events[-1]["delivery"] = "discarded_truncation"
                self.save()
                raise PermissionError("truncated_recovery_exhausted")
            return raw, parsed

    def _attempts_exhausted(self) -> bool:
        return self.max_upstream_attempts is not None and (
            sum(len(event["attempts"]) for event in self.events) >= self.max_upstream_attempts
        )

    def _metered_request(self, body: dict[str, Any], protocol: str, recovery_of: int | None = None):
        with self.lock:
            if self._attempts_exhausted():
                raise PermissionError("upstream_attempt_limit")
            if self.closed:
                raise PermissionError("gate_closed")
            if len(self.events) >= self.limit:
                raise PermissionError("request_budget_exhausted")

            req_idx = len(self.events) + 1
            body = dict(body)
            body["model"] = self.model
            requested_max = body.pop("max_completion_tokens", body.get("max_tokens", self.output))
            if type(requested_max) is not int or requested_max < 1:
                requested_max = self.output
            body["max_tokens"] = min(requested_max, self.output)

            # Remove unsupported client-specific fields before hitting upstream OpenAI endpoint
            for drop_k in ("reasoning_effort", "store", "metadata", "parallel_tool_calls", "service_tier"):
                body.pop(drop_k, None)

            if self.fsm_hook is not None:
                body = self.fsm_hook(body, req_idx, self.limit)

            body["messages"] = self._sanitize_messages_for_thinking(list(body.get("messages") or []))

            if self.thinking_enabled:
                body["thinking"] = {"type": "enabled"}
                # DeepSeek thinking mode ignores/forbids arbitrary temperature on some gateways; omit temperature when thinking is enabled
                body.pop("temperature", None)
                body.pop("top_p", None)
            else:
                body["thinking"] = {"type": "disabled"}
                if self.temperature is not None:
                    body["temperature"] = self.temperature

            body["stream"] = True
            body["stream_options"] = {"include_usage": True}

            row: dict[str, Any] = {
                "request": req_idx,
                "attempts": [],
                "protocol": protocol,
                "state": "reserved",
                "start_unix": time.time(),
                "usage": None,
            }
            if recovery_of is not None:
                row["recovery_of"] = recovery_of
            self.events.append(row)
            self.save()
            (self.root / f"request-{req_idx:04d}.json").write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")

            try:
                last_exc: Exception | None = None
                raw = b""
                parsed: dict[str, Any] = {}
                norm_u: dict[str, int] | None = None
                for attempt in range(3):
                    if self._attempts_exhausted():
                        raise PermissionError("upstream_attempt_limit")
                    # Logical quota is unchanged. Keep retry attempts separate from reported usage.
                    event = {"attempt": attempt + 1, "start_unix": time.time(), "state": "pending"}
                    row["attempts"].append(event)
                    self.save()
                    try:
                        raw = self.forward(body)
                        (self.root / f"response-{req_idx:04d}.bin").write_bytes(raw)
                        parsed = _parse_sse_openai_stream(raw)
                        norm_u = _normalize_usage(parsed.get("usage"))
                        if norm_u is None:
                            raise ValueError("provider usage missing or invalid")
                        event.update(state="settled", end_unix=time.time())
                        break
                    except (
                        TimeoutError,
                        urllib.error.URLError,
                        ConnectionError,
                        http.client.IncompleteRead,
                        OSError,
                        ValueError,
                    ) as exc:
                        event.update(state="unknown", error_type=type(exc).__name__, end_unix=time.time())
                        self.save()
                        if isinstance(exc, urllib.error.HTTPError) and exc.code in {400, 401, 403, 404, 422}:
                            raise
                        last_exc = exc
                        if attempt < 2 and self.retry_backoff_s > 0:
                            time.sleep(self.retry_backoff_s * (attempt + 1))
                else:
                    assert last_exc is not None
                    raise last_exc
                parsed["usage"] = norm_u
                row["finish_reason"] = parsed["finish_reason"]
                if parsed.get("reasoning_content") and parsed.get("tool_calls") and parsed["finish_reason"] != "length":
                    for tc in parsed["tool_calls"]:
                        if tc.get("id"):
                            self._reasoning_by_tool_call_id[str(tc["id"])] = parsed["reasoning_content"]
                row.update(state="settled", usage=norm_u)
                self._consecutive_unknowns = 0
                if norm_u["completion_tokens"] > body["max_tokens"]:
                    row["state"] = "provider_limit_violation"
                    self.closed = True
                return raw, parsed
            except Exception as error:
                if row["attempts"] and row["attempts"][-1]["state"] == "pending":
                    row["attempts"][-1].update(state="unknown", error_type=type(error).__name__, end_unix=time.time())
                row.update(state="unknown", error_type=type(error).__name__)
                self._consecutive_unknowns += 1
                if self._consecutive_unknowns >= 2:
                    self.closed = True
                raise
            finally:
                row["end_unix"] = time.time()
                self.save()

    def save(self) -> None:
        state = {
            "model": self.model,
            "max_requests": self.limit,
            "recover_length": self.recover_length,
            "max_upstream_attempts": self.max_upstream_attempts,
            "per_request_output_tokens": self.output,
            "thinking_enabled": self.thinking_enabled,
            "closed": self.closed,
            "events": self.events,
            "billing": "unknown unless provider invoice supplied",
        }
        pending = self.root / "ledger.tmp"
        pending.write_text(json.dumps(state, indent=2), encoding="utf-8")
        pending.replace(self.root / "ledger.json")


def serve_multi_harness_gate(gate: MultiHarnessGate) -> ThreadingHTTPServer:
    """Start local loopback HTTP server exposing both OpenAI and Anthropic endpoints."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any) -> None:
            pass

        def _check_auth(self) -> bool:
            bearer = self.headers.get("Authorization", "")
            x_key = self.headers.get("x-api-key", "")
            return bearer == f"Bearer {gate.token}" or x_key == gate.token

        def _send_bytes(self, status: int, content_type: str, raw: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def _send_error_json(self, status: int, code: str, anthropic_fmt: bool = False, detail: str | None = None) -> None:
            msg = detail or f"Gateway stopped request ({code})."
            if anthropic_fmt:
                payload = {"type": "error", "error": {"type": code, "message": msg}}
            else:
                payload = {"error": {"code": code, "type": code, "message": msg}}
            self._send_bytes(status, "application/json", json.dumps(payload).encode("utf-8"))

        def do_GET(self) -> None:
            if self.path.rstrip("/") in ("/v1/models", "/models"):
                payload = {
                    "object": "list",
                    "data": [{"id": gate.model, "object": "model", "owned_by": "chapter3_gate"}],
                }
                self._send_bytes(200, "application/json", json.dumps(payload).encode("utf-8"))
                return
            self._send_error_json(404, "not_found")

        def do_POST(self) -> None:
            clean_path = self.path.split("?", 1)[0].rstrip("/")
            is_anth = clean_path.endswith("/messages") or clean_path.endswith("/messages/count_tokens")
            if not self._check_auth():
                self._send_error_json(403, "access_denied", anthropic_fmt=is_anth)
                return

            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 8_000_000:
                    raise ValueError("invalid_size")
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    raise ValueError("not_dict")
            except Exception:
                self._send_error_json(400, "invalid_request", anthropic_fmt=is_anth)
                return

            # Free local token estimation endpoint used by Claude Code preflight (0 model calls)
            if clean_path.endswith("/messages/count_tokens"):
                approx_chars = len(json.dumps(body, ensure_ascii=False))
                est_toks = max(1, approx_chars // 4)
                self._send_bytes(200, "application/json", json.dumps({"input_tokens": est_toks}).encode("utf-8"))
                return

            if clean_path in ("/v1/messages", "/messages"):
                want_stream = bool(body.get("stream", False))
                oai_req = anthropic_to_openai_request(body, gate.model, gate.output)
                try:
                    _, parsed = gate.call_openai_core(oai_req, protocol="anthropic_messages")
                except PermissionError as exc:
                    self._send_error_json(400, "invalid_request_error", anthropic_fmt=True, detail=f"Gateway stopped request ({exc}).")
                    return
                except urllib.error.HTTPError as exc:
                    self._send_error_json(exc.code if 400 <= exc.code <= 599 else 502, "upstream_http_error", anthropic_fmt=True)
                    return
                except (TimeoutError, urllib.error.URLError):
                    self._send_error_json(504, "upstream_timeout", anthropic_fmt=True)
                    return
                except Exception:
                    self._send_error_json(502, "request_processing_failed", anthropic_fmt=True)
                    return

                anth_msg = parsed_openai_to_anthropic_json(parsed, body.get("model") or gate.model)
                if want_stream:
                    self._send_bytes(200, "text/event-stream", anthropic_json_to_sse(anth_msg))
                else:
                    self._send_bytes(200, "application/json", json.dumps(anth_msg, ensure_ascii=False).encode("utf-8"))
                return

            if clean_path in ("/v1/chat/completions", "/chat/completions"):
                msgs_chk = body.get("messages") or []
                if msgs_chk and "You are a title generator." in str(msgs_chk[0].get("content", "")):
                    want_s = bool(body.get("stream", True))
                    if want_s:
                        c = {"id": "title-local", "model": gate.model, "choices": [{"index": 0, "delta": {"content": "C3B Session"}, "finish_reason": "stop"}]}
                        self._send_bytes(200, "text/event-stream", f"data: {json.dumps(c)}\n\ndata: [DONE]\n\n".encode("utf-8"))
                    else:
                        self._send_bytes(200, "application/json", json.dumps({"id": "title-local", "object": "chat.completion", "model": gate.model, "choices": [{"index": 0, "message": {"role": "assistant", "content": "C3B Session"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}).encode("utf-8"))
                    return
                want_stream = bool(body.get("stream", True))
                try:
                    raw_sse, parsed = gate.call_openai_core(body, protocol="openai_chat")
                except PermissionError as exc:
                    self._send_error_json(400, "invalid_request_error", anthropic_fmt=False, detail=f"Gateway stopped request ({exc}).")
                    return
                except urllib.error.HTTPError as exc:
                    self._send_error_json(exc.code if 400 <= exc.code <= 599 else 502, "upstream_http_error", anthropic_fmt=False)
                    return
                except (TimeoutError, urllib.error.URLError):
                    self._send_error_json(504, "upstream_timeout", anthropic_fmt=False)
                    return
                except Exception:
                    self._send_error_json(502, "request_processing_failed", anthropic_fmt=False)
                    return

                if want_stream:
                    self._send_bytes(200, "text/event-stream", parsed_openai_to_sse(parsed, gate.model))
                else:
                    self._send_bytes(200, "application/json", parsed_openai_to_json(parsed, gate.model))
                return

            self._send_error_json(404, "unknown_endpoint", anthropic_fmt=is_anth)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
