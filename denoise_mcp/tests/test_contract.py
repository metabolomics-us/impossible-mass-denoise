"""The shared WCMC MCP contract (go-live spec section 3.2) against the real tools, no mocks.

Envelope, error shape, description length, the anonymous batch ceiling and the health report. The
HTTP `/healthz` route is asserted against a real process in `test_http_hosting.py`.
"""
import json

import pytest

import denoise_mcp
from denoise_mcp.contract import (ENVELOPE_OVERHEAD, RESPONSE_CAP_BYTES, ErrorCode, _error_text,
                              run_checks)
from denoise_mcp.limits import Limits
from denoise_mcp.tests.in_process import error_text, in_process

PEAKS = [[181.0707, 100.0], [100.5, 20.0], [123.9, 5.0], [85.0284, 40.0]]
ENVELOPE_KEYS = {"data", "provenance", "page", "partial", "truncated"}
CALLS = [
    ("clean_spectrum", {"peaks": PEAKS, "mode": "pos"}),
    ("clean_batch", {"spectra": [{"peaks": PEAKS, "mode": "pos"}], "stream": False}),
    ("explain_ion", {"mz": 100.5, "mode": "pos"}),
    ("service_info", {}),
]


def raw(result):
    assert not result.is_error, result.content
    return result.structured_content


@pytest.mark.parametrize("tool,args", CALLS)
async def test_every_tool_answers_in_the_contract_envelope(tool, args):
    async with in_process() as s:
        body = raw(await s.call_tool(tool, args))
    assert set(body) == ENVELOPE_KEYS
    assert body["data"]
    assert body["provenance"] == {"study_ids": [], "sample_ids": [], "job_ids": [], "file_refs": []}
    assert body["page"] == {"next_cursor": None, "has_more": False}
    assert body["partial"] == {"missing": []}
    assert body["truncated"] is False


async def test_truncated_is_true_when_the_answer_was_cut_to_fit():
    noisy = [[100.0 + i * 0.37, 5.0] for i in range(2000)]
    async with in_process(limits=Limits(max_result_peaks=5)) as s:
        body = raw(await s.call_tool("clean_spectrum", {"peaks": noisy, "mode": "neg"}))
    assert body["data"]["removed_truncated"]
    assert body["truncated"] is True


def test_the_envelope_fits_inside_the_20kb_response_cap():
    assert Limits().max_answer_bytes + ENVELOPE_OVERHEAD <= 20 * 1024


def parse_error(result):
    err = json.loads(error_text(result))
    assert set(err) - {"retry_after_seconds"} == {"code", "message", "retryable"}
    assert err["code"] in {c.value for c in ErrorCode}
    assert isinstance(err["retryable"], bool) and err["message"]
    return err


@pytest.mark.parametrize("tool,args", [
    ("clean_spectrum", {"peaks": PEAKS, "mode": "sideways"}),
    ("clean_spectrum", {"peaks": [], "mode": "pos"}),
    ("explain_ion", {"mz": -1.0, "mode": "pos"}),
    ("clean_batch", {"spectra": []}),
])
async def test_a_rejected_request_is_invalid_input_and_not_retryable(tool, args):
    async with in_process() as s:
        err = parse_error(await s.call_tool(tool, args))
    assert err["code"] == "INVALID_INPUT" and err["retryable"] is False


async def test_the_anonymous_batch_ceiling_is_50():
    assert Limits().max_batch == 50
    spec = {"peaks": PEAKS, "mode": "pos"}
    async with in_process() as s:
        info = raw(await s.call_tool("service_info", {}))["data"]
        ok = raw(await s.call_tool("clean_batch", {"spectra": [spec] * 50, "stream": False,
                                                   "explanations": False}))
        err = parse_error(await s.call_tool("clean_batch", {"spectra": [spec] * 51}))
    assert info["limits"]["max_batch"] == 50
    assert ok["data"]["summary"]["spectra"] == 50
    assert err["code"] == "INVALID_INPUT" and "maximum 50" in err["message"]


async def test_tool_descriptions_stay_under_300_characters():
    async with in_process() as s:
        tools = (await s.list_tools()).tools
    assert len(tools) == 4
    for tool in tools:
        assert len(tool.description) <= 300, (tool.name, len(tool.description))


def test_health_is_ok_degraded_or_down_by_which_check_failed():
    def boom():
        raise RuntimeError("table missing")

    def fine():
        return None

    ok = run_checks("1", [("a", fine), ("b", fine)], critical=("a",))
    degraded = run_checks("1", [("a", fine), ("b", boom)], critical=("a",))
    down = run_checks("1", [("a", boom), ("b", fine)], critical=("a",))
    assert (ok.status, degraded.status, down.status) == ("ok", "degraded", "down")
    assert [c.status for c in down.checks] == ["down", "ok"]
    assert all(c.latency_ms >= 0 for c in ok.checks) and ok.version == "1"


async def test_a_batch_that_would_overflow_is_trimmed_to_the_cap_and_says_what_was_dropped():
    noisy = [[100.0 + i * 0.37, 5.0] for i in range(120)]
    spectra = [{"peaks": noisy, "mode": "neg"}] * 50
    async with in_process() as s:
        result = await s.call_tool("clean_batch", {"spectra": spectra, "stream": False,
                                                   "explanations": False, "include_kept": True})
    body = raw(result)
    wire = len(json.dumps(body, separators=(",", ":")))
    assert wire <= RESPONSE_CAP_BYTES, wire
    kept = len(body["data"]["per_spectrum"])
    assert 0 < kept < 50
    assert body["truncated"] is True
    assert body["data"]["summary"]["spectra"] == 50            # the counts still cover the batch
    missing = body["partial"]["missing"]
    assert missing == [{"ref": "spectra[%d:50]" % kept,
                        "reason": missing[0]["reason"]}] and "max_answer_bytes" in missing[0]["reason"]


async def test_a_batch_that_fits_is_not_marked_truncated_or_partial():
    async with in_process() as s:
        body = raw(await s.call_tool("clean_batch", {"spectra": [{"peaks": PEAKS, "mode": "pos"}] * 3,
                                                     "stream": False}))
    assert body["truncated"] is False and body["partial"] == {"missing": []}


async def test_an_unknown_tool_is_not_found_and_not_retryable():
    async with in_process() as s:
        err = parse_error(await s.call_tool("no_such_tool", {}))
    assert err["code"] == "NOT_FOUND" and err["retryable"] is False


async def test_validation_errors_name_the_fields_and_nothing_else():
    async with in_process() as s:
        err = parse_error(await s.call_tool("clean_spectrum", {"peaks": PEAKS, "mode": "sideways",
                                                               "stream": 5}))
    assert err["code"] == "INVALID_INPUT" and err["retryable"] is False
    assert "mode" in err["message"] and "stream" in err["message"]
    for leaked in ("pydantic", "input_value", "sideways", "validation error", "Arguments"):
        assert leaked not in err["message"], err["message"]


def test_a_crash_is_internal_not_retryable_and_leaks_nothing():
    err = json.loads(_error_text("Error executing tool clean_spectrum: KeyError: '/srv/secret'"))
    assert err["code"] == "INTERNAL" and err["retryable"] is False
    assert "secret" not in err["message"]


def test_the_reported_version_is_the_package_version_not_a_constant():
    from denoise_mcp.server import build_server
    assert denoise_mcp.__version__ and denoise_mcp.__version__ != "1.0.0"
    assert build_server()._lowlevel_server.version == denoise_mcp.__version__
