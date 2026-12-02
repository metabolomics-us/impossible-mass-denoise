"""The shared WCMC MCP contract: result envelope, error shape and the uniform health report.

Every server in the bundle answers in the same shapes so a client (and a weaker model) learns them
once. Spec: go-live section 3.2 (envelope, errors) and the uniform `/healthz`.

* Envelope - `{data, provenance, page, partial, truncated}`. Denoise reads no studies, samples,
  jobs or files, so `provenance` is always empty; it is present so the shape is the same everywhere.
  Nothing here paginates, so `page` never has a next cursor. `partial.missing` lists inputs that
  could not be answered; a batch is refused as a whole, so today it is empty, but the field is part
  of the shape. `truncated` is true when the answer was cut to fit `max_answer_bytes`.
* Errors - a tool error whose text is the JSON `{code, message, retryable, retry_after_seconds?}`.
* Health - `{status: ok|degraded|down, version, checks: [{name, status, latency_ms}]}`.
"""
from __future__ import annotations

import json
import time
from enum import Enum
from typing import Callable, Generic, List, Optional, Tuple, TypeVar

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel, Field

T = TypeVar("T")


class Provenance(BaseModel):
    study_ids: List[str] = Field(default_factory=list)
    sample_ids: List[str] = Field(default_factory=list)
    job_ids: List[str] = Field(default_factory=list)
    file_refs: List[str] = Field(default_factory=list)


class Page(BaseModel):
    next_cursor: Optional[str] = None
    has_more: bool = False


class Missing(BaseModel):
    ref: str
    reason: str


class Partial(BaseModel):
    missing: List[Missing] = Field(default_factory=list)


class Envelope(BaseModel, Generic[T]):
    data: T
    provenance: Provenance = Field(default_factory=Provenance)
    page: Page = Field(default_factory=Page)
    partial: Partial = Field(default_factory=Partial)
    truncated: bool = False


# The contract's hard ceiling on one response, envelope included.
RESPONSE_CAP_BYTES = 20 * 1024

# Bytes the wrapper adds around `data`. `max_answer_bytes` (20000) budgets `data`; the contract's
# 20 KB response cap (20480) still holds because the wrapper is far smaller than the 480 B of slack.
ENVELOPE_OVERHEAD = len(json.dumps(
    Envelope[dict](data={}).model_dump(mode="json"), separators=(",", ":")))


# ---------------------------------------------------------------- errors


class ErrorCode(str, Enum):
    UNAUTHENTICATED = "UNAUTHENTICATED"
    FORBIDDEN = "FORBIDDEN"
    INVALID_INPUT = "INVALID_INPUT"
    NOT_FOUND = "NOT_FOUND"
    RATE_LIMITED = "RATE_LIMITED"
    OVERLOADED = "OVERLOADED"
    TIMEOUT = "TIMEOUT"
    UPSTREAM_UNAVAILABLE = "UPSTREAM_UNAVAILABLE"
    INTERNAL = "INTERNAL"


def tool_error(code: ErrorCode, message: str, retryable: bool = False,
               retry_after_seconds: Optional[int] = None) -> ToolError:
    """The contract's error, as the text of an MCP tool error (`is_error=true`)."""
    body = {"code": code.value, "message": message, "retryable": retryable}
    if retry_after_seconds is not None:
        body["retry_after_seconds"] = retry_after_seconds
    return ToolError(json.dumps(body, separators=(",", ":")))


def _error_text(text: str) -> str:
    """The contract JSON for whatever error text the SDK produced for a failed tool call."""
    start = text.find('{"code":')
    if start >= 0:
        try:
            body = json.loads(text[start:])
            if body.get("code") in {c.value for c in ErrorCode}:
                return json.dumps(body, separators=(",", ":"))
        except ValueError:
            pass
    # Not raised by our code: an unknown tool or the SDK rejecting the arguments against the input
    # schema (the caller's mistake, never worth repeating), or a tool crashed (ours; also
    # deterministic, so not retryable either). Raw SDK text can carry rejected values and internals,
    # so none of it is passed on.
    if "Unknown tool" in text:
        code, message = ErrorCode.NOT_FOUND, "unknown tool; list the available tools with tools/list"
    elif "validation error" in text:
        fields = sorted({ln.strip() for ln in text.splitlines()[1:]
                         if ln and not ln[0].isspace()})
        code, message = ErrorCode.INVALID_INPUT, (
            "invalid arguments: " + ", ".join(fields) if fields else "invalid arguments")
    else:
        code, message = ErrorCode.INTERNAL, "the tool failed unexpectedly; the request was not answered"
    return json.dumps({"code": code.value, "message": message, "retryable": False},
                      separators=(",", ":"))


class ContractServer(MCPServer):
    """An `MCPServer` whose failed tool calls all carry the contract's error JSON as their text.

    The SDK prefixes a raised `ToolError` with "Error executing tool <name>: " and reports argument
    validation failures and crashes in its own wording; this normalizes all three.
    """

    async def _handle_call_tool(self, ctx, params):
        result = await super()._handle_call_tool(ctx, params)
        if isinstance(result, CallToolResult) and result.is_error:
            text = "".join(c.text for c in result.content if isinstance(c, TextContent))
            result = CallToolResult(content=[TextContent(type="text", text=_error_text(text))],
                                    is_error=True)
        return result


# ---------------------------------------------------------------- health


class Check(BaseModel):
    name: str
    status: str
    latency_ms: float


class Health(BaseModel):
    status: str
    version: str
    checks: List[Check]


def run_checks(version: str, probes: List[Tuple[str, Callable[[], None]]],
               critical: Tuple[str, ...]) -> Health:
    """Run each probe and time it. A failed critical probe is `down`; any other failure `degraded`."""
    checks: List[Check] = []
    for name, probe in probes:
        start = time.perf_counter()
        try:
            probe()
            status = "ok"
        except Exception:                                   # a probe that raises is a failed check
            status = "down"
        checks.append(Check(name=name, status=status,
                            latency_ms=round((time.perf_counter() - start) * 1000.0, 3)))
    if any(c.status != "ok" and c.name in critical for c in checks):
        overall = "down"
    elif any(c.status != "ok" for c in checks):
        overall = "degraded"
    else:
        overall = "ok"
    return Health(status=overall, version=version, checks=checks)
