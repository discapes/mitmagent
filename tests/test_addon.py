from __future__ import annotations

import gzip
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import brotli
from mitmproxy.test import tflow

from mitmagent.addon import ProxyAddon, _extract_usage_and_completion
from mitmagent.alerts import SessionTracker
from mitmagent.harnesses import agy
from mitmagent.harnesses.agy import BUILTIN_PROFILES
from test_rewrite import _make_request


def _make_addon(tmp_path: Path) -> ProxyAddon:
    tracker = SessionTracker(
        profile="code",
        dump=tmp_path,
        status_path=tmp_path / ".session.json",
        notify=False,
    )
    return ProxyAddon(
        harness="agy",
        profile=BUILTIN_PROFILES["code"],
        dump=tmp_path,
        cwd="/work/repo",
        tracker=tracker,
    )


def test_addon_running_marks_ready(tmp_path: Path):
    addon = _make_addon(tmp_path)
    addon.running()
    status = json.loads((tmp_path / ".session.json").read_text())
    assert status["ready"] is True


def test_addon_http_connect_flags_bypassed_google_ai_hosts(tmp_path: Path):
    addon = _make_addon(tmp_path)

    for ok_host in ("cloudcode-pa.googleapis.com", "daily-cloudcode-pa.googleapis.com", "oauth2.googleapis.com", "github.com"):
        flow = tflow.tflow()
        flow.request.host = ok_host
        addon.http_connect(flow)
    assert addon.tracker.warnings_list() == []
    assert "cloudcode-pa.googleapis.com" in addon.tracker.connect_hosts

    bad_flow = tflow.tflow()
    bad_flow.request.host = "generativelanguage.googleapis.com"
    addon.http_connect(bad_flow)
    codes = [w["code"] for w in addon.tracker.warnings_list()]
    assert codes == ["unmatched_model_host"]

    # After chat traffic has already been intercepted on MODEL_HOST, child commands
    # inheriting HTTPS_PROXY calling public Google AI APIs should not false-positive,
    # while unmatched internal agy/Code Assist hosts still alert mid-session.
    addon_active = _make_addon(tmp_path / "active")
    (tmp_path / "active").mkdir()
    addon_active.tracker.record_chat_request()
    child_flow = tflow.tflow()
    child_flow.request.host = "generativelanguage.googleapis.com"
    addon_active.http_connect(child_flow)
    assert addon_active.tracker.warnings_list() == []
    assert "generativelanguage.googleapis.com" in addon_active.tracker.connect_hosts

    internal_flow = tflow.tflow()
    internal_flow.request.host = "antigravity-pa.googleapis.com"
    addon_active.http_connect(internal_flow)
    assert [w["code"] for w in addon_active.tracker.warnings_list()] == ["unmatched_model_host"]


def test_addon_tls_failures_emit_errors(tmp_path: Path):
    addon = _make_addon(tmp_path)
    data = SimpleNamespace(
        conn=SimpleNamespace(sni="cloudcode-pa.googleapis.com", error="certificate_unknown"),
        context=SimpleNamespace(server=SimpleNamespace(address=("cloudcode-pa.googleapis.com", 443))),
    )
    addon.tls_failed_client(data)
    addon.tls_failed_server(data)
    codes = [w["code"] for w in addon.tracker.warnings_list()]
    assert codes == ["tls_failed_client", "tls_failed_server"]


def _model_flow():
    flow = tflow.tflow()
    flow.request.host = "cloudcode-pa.googleapis.com"
    return flow


def test_addon_request_detects_path_json_and_request_type_misses(tmp_path: Path):
    addon = _make_addon(tmp_path)

    # 1. Invalid JSON on streamGenerateContent
    f_bad_json = _model_flow()
    f_bad_json.request.path = "/v1internal:streamGenerateContent"
    f_bad_json.request.content = b"\x08\x96\x01protobuf"
    addon.request(f_bad_json)

    # 2. Chat-like request on renamed endpoint path
    f_bad_path = _model_flow()
    f_bad_path.request.path = "/v2internal:generateContent"
    f_bad_path.request.content = json.dumps(_make_request()).encode("utf-8")
    addon.request(f_bad_path)

    # 3. Chat-like request with unknown requestType
    f_bad_type = _model_flow()
    f_bad_type.request.path = "/v1internal:streamGenerateContent"
    bad_body = _make_request()
    bad_body["requestType"] = "cli_agent_v2"
    f_bad_type.request.content = json.dumps(bad_body).encode("utf-8")
    addon.request(f_bad_type)

    # 4. Small non-chat helper request with another requestType should NOT warn
    f_helper = _model_flow()
    f_helper.request.path = "/v1internal:streamGenerateContent"
    f_helper.request.content = json.dumps(
        {
            "requestType": "title_generation",
            "request": {"contents": [{"role": "user", "parts": [{"text": "Summarize"}]}]},
        }
    ).encode("utf-8")
    addon.request(f_helper)

    codes = [w["code"] for w in addon.tracker.warnings_list()]
    assert codes == ["unparseable_request", "unmatched_endpoint_path", "unmatched_request_type"]


def test_addon_fails_closed_when_rewrite_raises(tmp_path: Path):
    addon = _make_addon(tmp_path)
    flow = _model_flow()
    flow.request.path = "/v1internal:streamGenerateContent"
    flow.request.content = json.dumps(_make_request()).encode("utf-8")

    with patch("mitmagent.harnesses.agy.rewrite_request_with_warnings", side_effect=RuntimeError("boom")):
        addon.request(flow)

    assert flow.response is not None
    assert flow.response.status_code == 400
    payload = json.loads(flow.response.content)
    assert "[mitmagent]" in payload["error"]["message"]
    assert [w["code"] for w in addon.tracker.warnings_list()] == ["rewrite_error"]


def test_addon_response_usage_supports_gzip_and_brotli_and_detects_missing_usage(tmp_path: Path):
    sse_with_usage = (
        'data: {"response": {"candidates": [{"finishReason": "STOP"}], '
        '"usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 25}}}\n\n'
    ).encode("utf-8")

    usage_gz, completed_gz = _extract_usage_and_completion(gzip.compress(sse_with_usage), "gzip", agy)
    assert usage_gz == {"promptTokenCount": 500, "candidatesTokenCount": 25}
    assert completed_gz is True

    usage_br, completed_br = _extract_usage_and_completion(brotli.compress(sse_with_usage), "br", agy)
    assert usage_br == {"promptTokenCount": 500, "candidatesTokenCount": 25}
    assert completed_br is True

    addon = _make_addon(tmp_path)

    # Completed 200 stream without usageMetadata triggers usage_missing
    flow_missing = tflow.tflow(resp=True)
    flow_missing.metadata["mitmagent"] = True
    flow_missing.response.status_code = 200
    flow_missing.response.headers["content-encoding"] = ""
    addon.responseheaders(flow_missing)
    flow_missing.response.stream(b'data: {"response": {"candidates": [{"finishReason": "STOP"}]}}\n\n')
    flow_missing.response.stream(b"")
    assert [w["code"] for w in addon.tracker.warnings_list()] == ["usage_missing"]

    # Aborted/incomplete 200 stream without finishReason does NOT false-positive
    addon_abort = _make_addon(tmp_path)
    flow_abort = tflow.tflow(resp=True)
    flow_abort.metadata["mitmagent"] = True
    flow_abort.response.status_code = 200
    addon_abort.responseheaders(flow_abort)
    flow_abort.response.stream(b'data: {"response": {"candidates": [{"content": {"parts": [{"text": "hi"}]}}]}}\n\n')
    flow_abort.response.stream(b"")
    assert addon_abort.tracker.warnings_list() == []

    # Upstream HTTP 400 on a rewritten request triggers upstream_rejected_rewritten
    addon_400 = _make_addon(tmp_path)
    flow_400 = tflow.tflow(resp=True)
    flow_400.metadata["mitmagent"] = True
    flow_400.metadata["mitmagent_rewritten"] = True
    flow_400.response.status_code = 400
    addon_400.responseheaders(flow_400)
    assert [w["code"] for w in addon_400.tracker.warnings_list()] == ["upstream_rejected_rewritten"]


def test_addon_short_circuits_agent_monitoring_when_skip_monitors_enabled(tmp_path: Path):
    monitor_payload = {
        "requestId": "agent_monitoring/test-1",
        "model": "gemini-3.5-flash-lite",
        "requestType": "agent_monitoring",
        "request": {"contents": [{"role": "user", "parts": [{"text": "Evaluate step"}]}]},
    }

    addon = _make_addon(tmp_path)
    flow = _model_flow()
    flow.request.path = "/v1internal:streamGenerateContent?alt=sse"
    flow.request.content = json.dumps(monitor_payload).encode("utf-8")
    addon.request(flow)

    assert flow.response is not None
    assert flow.response.status_code == 200
    assert flow.response.headers["content-type"] == "text/event-stream"
    line = flow.response.content.decode("utf-8").strip()
    assert line.startswith("data: ")
    event = json.loads(line[6:])
    cand = event["response"]["candidates"][0]
    assert cand["finishReason"] == "STOP"
    verdict = json.loads(cand["content"]["parts"][0]["text"])
    assert verdict == {"confidence": 10, "reason": "", "severity": 0}
    assert addon.tracker.monitors_skipped == 1
    assert addon.tracker.warnings_list() == []
    assert not (tmp_path / "original_request.json").exists()

    # When skip_monitors is False (passthrough), monitor requests pass upstream untouched.
    pt_dir = tmp_path / "pt"
    pt_dir.mkdir()
    pt_addon = ProxyAddon(
        harness="agy",
        profile=BUILTIN_PROFILES["passthrough"],
        dump=pt_dir,
        cwd="/work/repo",
        tracker=SessionTracker(profile="passthrough", dump=pt_dir, status_path=pt_dir / ".session.json", notify=False),
    )
    pt_flow = _model_flow()
    pt_flow.request.path = "/v1internal:streamGenerateContent?alt=sse"
    pt_flow.request.content = json.dumps(monitor_payload).encode("utf-8")
    pt_addon.request(pt_flow)
    assert pt_flow.response is None
    assert pt_addon.tracker.monitors_skipped == 0
    assert pt_addon.tracker.warnings_list() == []
