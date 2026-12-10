import json

from mitmproxy.test import tflow

from mitmagent import audit
from mitmagent.addon import ProxyAddon
from mitmagent.alerts import SessionTracker
from mitmagent.config import load_profile
from mitmagent.harnesses import claude, codex


def profile(name, harness, tmp_path):
    return load_profile(name, harness=harness, user_profiles_dir=tmp_path)


def resumed_claude_body():
    """A resumed session: Claude re-declares the tools it started with and announces T3's late MCP tools."""
    added = "The following tools just became available and are ready to use:\nmcp__t3-code__html_render"
    return {
        "stream": True,
        "system": [{"type": "text", "text": "x-anthropic-billing-header: cc_prompt_id=1"}],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "hi"}]},
            {
                "role": "system",
                "content": [
                    {"type": "text", "text": added},
                    {"type": "tool_addition", "tool": {"type": "tool_definition", "definition": {"name": "mcp__t3-code__html_render"}}},
                ],
            },
        ],
        "tools": [{"name": name, "input_schema": {}} for name in ("Artifact", "Bash", "Read", "mcp__github__push")],
    }


def test_launched_tools_reads_the_effective_option():
    assert claude.launched_tools(["--tools=Bash,Read", "-p", "hi"]) == {"Bash", "Read"}
    assert claude.launched_tools(["--tools", "Bash Read"]) == {"Bash", "Read"}
    assert claude.launched_tools(["--tools=default"]) is None
    assert claude.launched_tools(["-p", "--", "--tools=Bash"]) is None


def test_claude_enforces_launched_tools_on_resumed_sessions(tmp_path, monkeypatch):
    monkeypatch.setattr(claude, "_LAUNCHED_TOOLS", frozenset(claude.CORE_TOOLS))
    p = profile("code", "claude", tmp_path)
    body = resumed_claude_body()
    assert audit.findings(claude.view(body), p, claude) == [
        "tool Artifact",
        "tool mcp__t3-code__html_render",
        "listed mcp__t3-code__html_render",
    ]
    result, _ = claude.rewrite_request_with_warnings(body, p, cwd="/work")
    assert [t["name"] for t in result["tools"]] == ["Bash", "Read", "mcp__github__push"]
    assert audit.findings(claude.view(result), p, claude) == []


def test_audit_reports_t3_prompt_text_and_disallowed_codex_tools(tmp_path):
    p = profile("code", "codex", tmp_path)
    body = {
        "input": [
            {"type": "additional_tools", "role": "developer", "tools": [
                {"type": "namespace", "name": "functions", "tools": [{"name": "exec"}, {"name": "request_user_input"}]},
            ]},
            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "## T3 Code orchestration\n\nUse delegates."}]},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        ]
    }
    assert audit.findings(codex.view(body), p, codex) == [
        "tool functions.request_user_input",
        "text ## T3 Code orchestration",
    ]
    assert audit.findings(codex.view(body), profile("passthrough", "codex", tmp_path), codex) == []


def test_addon_alerts_once_when_a_rewritten_request_keeps_removed_content(tmp_path, monkeypatch):
    monkeypatch.setattr(claude, "_LAUNCHED_TOOLS", frozenset({"Bash"}))
    p = profile("code", "claude", tmp_path)
    # A profile that keeps Artifact in the declarations while Claude was launched without it.
    monkeypatch.setattr(claude, "rewrite_request_with_warnings", lambda body, profile, cwd: (body, []))
    tracker = SessionTracker(profile="code", dump=tmp_path, notify=False)
    addon = ProxyAddon(profile=p, dump=tmp_path, cwd="/work", harness="claude", tracker=tracker)
    flow = tflow.tflow()
    flow.request.method = "POST"
    flow.request.url = "https://api.anthropic.com/v1/messages"
    flow.request.content = json.dumps(resumed_claude_body()).encode()
    addon.request(flow)
    addon.request(flow)
    [warning] = tracker.warnings_list()
    assert (warning["code"], warning["count"]) == ("unremoved_content", 2)
    assert "tool Artifact" in warning["detail"]


def test_audit_command_fails_on_a_capture_that_keeps_removed_content(tmp_path, monkeypatch, capsys):
    from mitmagent.cli import main

    run = tmp_path / "mitmagent" / "claude" / "passthrough" / "run-1"
    run.mkdir(parents=True)
    (run / "original_request.json").write_text(json.dumps(resumed_claude_body()))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    # The command sets the launched tools for its one-shot process; restore them for later tests.
    monkeypatch.setattr(claude, "_LAUNCHED_TOOLS", claude._LAUNCHED_TOOLS)
    monkeypatch.setattr(claude, "rewrite_request_with_warnings", lambda body, profile, cwd: (body, []))
    try:
        main(["audit", "claude"])
    except SystemExit as exc:
        assert exc.code == 1
    assert "tool Artifact" in capsys.readouterr().out
