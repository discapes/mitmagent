import json
import os
import subprocess
import sys
from pathlib import Path

from mitmproxy.test import tflow
from mitmproxy.websocket import WebSocketMessage

from mitmagy.addon import ProxyAddon
from mitmagy.alerts import SessionTracker
from mitmagy.capture import finish_run, latest_run, publish_run, start_run
from mitmagy.cli import parse_run_args, resolve_profile
from mitmagy.config import load_profile
from mitmagy.harnesses import claude, codex
from mitmagy.inspect import format_stats, render_diff_html


def profile(name, harness, tmp_path):
    return load_profile(name, harness=harness, user_profiles_dir=tmp_path)


def test_symlink_skips_self_and_forwards_colliding_native_options(tmp_path):
    bin_dir = tmp_path / "bin"
    real_dir = tmp_path / "native"
    bin_dir.mkdir()
    real_dir.mkdir()
    wrapper = bin_dir / "codex"
    wrapper.symlink_to(Path(sys.executable).parent / "mitmagy")
    native = real_dir / "codex"
    native.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\nexit 27\n')
    native.chmod(0o700)
    args = ["exec", "--profile", "native-profile", "--", "--bare"]
    result = subprocess.run(
        [wrapper, *args],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": os.pathsep.join(map(str, [bin_dir, real_dir])),
            "XDG_CONFIG_HOME": str(tmp_path),
            "XDG_CACHE_HOME": str(tmp_path),
            "MITMAGY_NO_NOTIFY": "1",
        },
    )
    assert result.returncode == 27, result.stderr
    assert result.stdout.splitlines() == ["--no-daemon", *args]


def test_claude_native_flags_and_profile_inheritance(tmp_path):
    (tmp_path / "review.yaml").write_text(
        "extends: code\nsystem_prompt: Review {cwd}\ndrop_tools: [Write, Edit]\n"
    )
    opts, native = parse_run_args(["-P", "review", "claude", "--bare", "--", "review"])
    p = resolve_profile(opts, user_profiles_dir=tmp_path)
    args = claude.launch(p, native, {}, "/work")
    assert args == [
        "--system-prompt",
        "Review /work",
        "--tools=Bash,Read,AskUserQuestion,Skill,ToolSearch",
        *native,
    ]
    explicit = ["--system-prompt=Mine", "--tools", "Bash", "-p", "hello"]
    assert claude.launch(p, explicit, {}, "/work") == explicit
    assert all(not arg.startswith("--tools") for arg in claude.launch(p, ["--restricted"], {}, "/work"))
    assert claude.launch(profile("passthrough", "claude", tmp_path), native, {}, "/work") == native


def test_claude_stream_keeps_full_capture_and_combines_usage(tmp_path):
    p = profile("code", "claude", tmp_path)
    a = ProxyAddon(
        profile=p,
        dump=tmp_path,
        cwd="/work",
        harness="claude",
        tracker=SessionTracker(profile="code", dump=tmp_path, notify=False),
    )
    flow = tflow.tflow(resp=True)
    flow.request.url = "https://api.anthropic.com/v1/messages?beta=true"
    flow.request.method = "POST"
    billing = {"type": "text", "text": "x-anthropic-billing-header: example"}
    msg = {"role": "user", "content": "hello"}
    added = {"type": "tool_addition", "tool": {"definition": {"name": "mcp__docs__read"}}}
    full = {
        "stream": True,
        "system": [billing, {"type": "text", "text": "Prompt"}],
        "messages": [msg, {"role": "system", "content": [added]}],
        "tools": [{"name": "Read"}],
    }
    original = json.dumps(full, indent=2).encode()
    flow.request.content = original
    a.request(flow)
    assert flow.request.content == original
    flow.request.content = json.dumps({"stream": True, "system": [billing], "messages": [msg]}).encode()
    a.request(flow)
    assert json.loads((tmp_path / "request.json").read_text()) == full
    assert "mcp__docs__read" in format_stats("code", base_dump=tmp_path)
    a.responseheaders(flow)
    events = [
        {
            "type": "message_start",
            "message": {
                "usage": {"input_tokens": 3, "cache_read_input_tokens": 6, "cache_creation_input_tokens": 2}
            },
        },
        {"type": "message_delta", "usage": {"output_tokens": 4}},
        {"type": "message_stop"},
    ]
    for event in events:
        data = ("data: " + json.dumps(event) + "\n\n").encode()
        assert flow.response.stream(data) == data
    flow.response.stream(b"")
    assert json.loads((tmp_path / "usage.json").read_text()) == {
        "promptTokenCount": 11,
        "cachedContentTokenCount": 6,
        "candidatesTokenCount": 4,
        "totalTokenCount": 15,
    }


def _context(role, *pairs):
    return {
        "type": "message",
        "role": role,
        "content": [{"type": "input_text", "text": v} for _, v in pairs],
        "internal_chat_message_metadata_passthrough": {
            "content_item_kinds": [k for k, _ in pairs],
            "content_item_metadata": [{"index": i} for i in range(len(pairs))],
        },
    }


def test_codex_websocket_preserves_delta_and_unknown_context(tmp_path):
    p = profile("code", "codex", tmp_path)
    a = ProxyAddon(
        profile=p,
        dump=tmp_path,
        cwd="/repo",
        harness="codex",
        tracker=SessionTracker(profile="code", dump=tmp_path, notify=False),
    )
    flow = tflow.twebsocketflow()
    flow.request.url = "https://chatgpt.com/backend-api/codex/responses"
    flow.request.headers["originator"] = "codex_exec"

    def frame(obj, client=True):
        data = json.dumps(obj, indent=1).encode()
        message = WebSocketMessage(1, client, data)
        flow.websocket.messages.append(message)
        a.websocket_message(flow)
        return message.content

    warmup = {"type": "response.create", "generate": False, "input": []}
    frame(warmup)
    frame({"type": "response.completed", "response": {}}, False)
    assert not list(tmp_path.glob("*.json"))
    tools = [
        {
            "type": "namespace",
            "name": "functions",
            "tools": [{"name": "exec_command"}, {"name": "create_goal"}],
        },
        {"type": "namespace", "name": "collaboration", "tools": [{"name": "spawn_agent"}]},
        {"type": "function", "name": "mcp__docs__read"},
    ]
    user = _context("user", ("user.text", "<skills_instructions>verbatim</skills_instructions>"))
    dev = _context(
        "developer",
        ("model.base_instructions", "Stock"),
        ("permissions.instructions", "Read only"),
        ("plugins.recommendations", "Suggestions"),
        ("future.field", "Keep"),
    )
    body = {
        "type": "response.create",
        "previous_response_id": "warmup-id",
        "input": [{"type": "additional_tools", "role": "developer", "tools": tools}, dev, user],
    }
    sent = json.loads(frame(body))
    assert sent["previous_response_id"] == body["previous_response_id"]
    decl, changed, same = sent["input"]
    assert list(dict(codex.flatten(decl["tools"]))) == ["functions.exec_command", "mcp__docs__read"]
    assert [b["text"] for b in changed["content"]] == [p.system_prompt, "Read only", "Keep"]
    assert changed["internal_chat_message_metadata_passthrough"]["content_item_metadata"] == [
        {"index": 0},
        {"index": 1},
        {"index": 3},
    ]
    assert same == user
    delta = {
        "type": "response.create",
        "previous_response_id": "reply-id",
        "input": [{"type": "function_call_output", "call_id": "call-id", "output": "done"}],
    }
    assert frame(delta) == json.dumps(delta, indent=1).encode()
    frame(
        {
            "type": "response.completed",
            "response": {
                "usage": {
                    "input_tokens": 25,
                    "output_tokens": 8,
                    "output_tokens_details": {"reasoning_tokens": 3},
                    "total_tokens": 33,
                }
            },
        },
        False,
    )
    assert a.tracker.chat_requests == 2
    assert json.loads((tmp_path / "request.json").read_text()) == sent
    assert json.loads((tmp_path / "usage.json").read_text())["candidatesTokenCount"] == 5
    assert "functions.exec_command" in render_diff_html("code", base_dump=tmp_path)


def test_codex_http_only_changes_identified_cli_turns(tmp_path):
    p = profile("code", "codex", tmp_path)
    a = ProxyAddon(
        profile=p,
        dump=tmp_path,
        cwd="/work",
        harness="codex",
        tracker=SessionTracker(profile="code", dump=tmp_path, notify=False),
    )
    flow = tflow.tflow()
    flow.request.method = "POST"
    flow.request.url = "https://api.openai.com/v1/responses"
    body = {
        "instructions": "Stock",
        "input": [{"role": "user", "content": "hello"}],
        "tools": [{"type": "function", "name": "shell_command"}, {"type": "function", "name": "spawn_agent"}],
    }
    data = json.dumps(body).encode()
    flow.request.content = data
    a.request(flow)
    assert flow.request.content == data
    flow.request.headers["originator"] = "codex_cli_rs"
    flow.request.headers["x-codex-turn-metadata"] = '{"request_kind":"auxiliary"}'
    a.request(flow)
    assert flow.request.content == data
    flow.request.headers["x-codex-turn-metadata"] = '{"request_kind":"turn","thread_source":"thread_title"}'
    a.request(flow)
    assert flow.request.content == data
    del flow.request.headers["x-codex-turn-metadata"]
    a.request(flow)
    assert json.loads(flow.request.content) == {
        **body,
        "instructions": p.system_prompt,
        "tools": body["tools"][:1],
    }


def test_capture_cleanup_keeps_active_and_published_runs(tmp_path):
    active = start_run(tmp_path)
    published = start_run(tmp_path)
    publish_run(published)
    finish_run(published)
    for _ in range(5):
        finish_run(start_run(tmp_path))
    assert active.is_dir()
    assert latest_run(tmp_path) == published
    assert published.is_dir()
