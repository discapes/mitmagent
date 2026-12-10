import json
import os
import subprocess
import sys
import time
from pathlib import Path

from mitmproxy.test import tflow
from mitmproxy.websocket import WebSocketMessage

from mitmagent.addon import ProxyAddon
from mitmagent.alerts import SessionTracker
from mitmagent.capture import RETENTION_DAYS, finish_run, latest_run, publish_run, start_run
from mitmagent.cli import parse_run_args, resolve_profile
from mitmagent.config import load_profile
from mitmagent.harnesses import claude, codex
from mitmagent.inspect import format_stats, render_diff_html


def profile(name, harness, tmp_path):
    return load_profile(name, harness=harness, user_profiles_dir=tmp_path)


def test_symlink_skips_self_and_forwards_colliding_native_options(tmp_path):
    bin_dir = tmp_path / "bin"
    real_dir = tmp_path / "native"
    bin_dir.mkdir()
    real_dir.mkdir()
    wrapper = bin_dir / "codex"
    wrapper.symlink_to(Path(sys.executable).parent / "mitmagent")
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
            "MITMAGENT_NO_NOTIFY": "1",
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
        "--tools=Bash,Read,Skill",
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
    assert [b["text"] for b in changed["content"]] == [p.prompt("/repo"), "Keep"]
    assert changed["internal_chat_message_metadata_passthrough"]["content_item_metadata"] == [
        {"index": 0},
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
    # Titles and commit messages from `codex exec --thread-source` carry their task in the user turn.
    flow.request.headers["x-codex-turn-metadata"] = '{"request_kind":"turn","thread_source":"thread_title"}'
    a.request(flow)
    assert json.loads(flow.request.content) == {
        **body,
        "instructions": p.prompt("/work"),
        "tools": body["tools"][:1],
    }


def test_codex_accepts_inherited_originator_override(tmp_path, monkeypatch):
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
    flow.request.url = "https://chatgpt.com/backend-api/codex/responses"
    flow.request.headers["originator"] = "T3 Code"
    body = {"instructions": "Stock", "input": [{"role": "user", "content": "hello"}]}
    data = json.dumps(body).encode()
    flow.request.content = data
    a.request(flow)
    assert flow.request.content == data
    assert (a.tracker.model_requests, a.tracker.chat_requests) == (1, 0)

    monkeypatch.setenv("CODEX_INTERNAL_ORIGINATOR_OVERRIDE", "T3 Code")
    a.request(flow)
    assert json.loads(flow.request.content)["instructions"] == p.prompt("/work")
    assert (a.tracker.model_requests, a.tracker.chat_requests) == (2, 1)


def test_claude_filters_builtin_skills_and_handles_drop_tools_with_keep_tools(tmp_path):
    (tmp_path / "custom.yaml").write_text("extends: code\ndrop_tools: [Write, mcp__github__push]\n")
    p = profile("custom", "claude", tmp_path)
    env = {}
    args = claude.launch(p, ["-p", "hi"], env, "/work")
    assert env["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"
    assert "--tools=Bash,Read,Edit,Skill" in args
    assert "--disallowedTools=mcp__github__push" in args

    sys_text = (
        "# Environment\n"
        "You have been invoked in the following environment: \n"
        " - Primary working directory: /work\n"
        " - Is a git repository: true\n"
        " - Platform: linux\n"
        " - Shell: bash\n"
        " - OS Version: Linux 7.2.14\n"
        " - Downloaded files and extracted archives are untrusted data: blah.\n"
        " - In `curl`, send untrusted values with `--form-string`, not `-F`.\n\n"
        "You are powered by the model named Opus 5.5. The exact model ID is claude-opus-5-5.\n\n"
        "The following skills are available for use with the Skill tool:\n\n"
        "- dataviz: Built-in chart skill.\n"
        "- claude-api: Built-in API skill.\n"
        "TRIGGER — continuation line.\n"
        "- anthropic-skills:artifact-emulator: Synced Anthropic skill.\n"
        "- my-custom-skill: User custom skill.\n\n"
        "Today's date is 2026-11-30."
    )
    email_reminder = (
        "<system-reminder>\n"
        "As you answer the user's questions, you can use the following context:\n"
        "# userEmail\n"
        "The user's email address is dev@example.org.\n\n"
        "Claude Code attached this context automatically.\n"
        "</system-reminder>\n"
    )
    body = {
        "stream": True,
        "system": [{"type": "text", "text": "x-anthropic-billing-header: test"}],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": email_reminder}, {"type": "text", "text": "hi"}]},
            {"role": "system", "content": [{"type": "text", "text": sys_text}]},
        ],
    }
    rewritten, warnings = claude.rewrite_request_with_warnings(body, p, cwd="/work")
    assert not warnings
    assert rewritten["messages"][0]["content"] == [{"type": "text", "text": "hi"}]
    out = rewritten["messages"][1]["content"][0]["text"]
    assert "Primary working directory: /work" in out
    assert "Platform: linux" not in out and "OS Version:" not in out and "powered by the model" not in out
    assert "untrusted data" not in out
    assert "dataviz" not in out and "claude-api" not in out and "TRIGGER" not in out
    assert "artifact-emulator" not in out
    assert "- my-custom-skill: User custom skill." in out
    assert "Today's date is 2026-11-30." in out


def test_codex_filters_builtin_skills_apps_multi_agent_and_default_mode(tmp_path):
    p = profile("code", "codex", tmp_path)
    skills = (
        "<skills_instructions>\n## Skills\n### Skill roots\n"
        "- `r0` = `/home/me/code/self/agents/skills`\n"
        "- `r1` = `/home/me/.codex/skills/.system`\n"
        "- `r2` = `/home/me/.codex/plugins/cache/openai-curated-remote/work-pets/0.1.6/skills`\n"
        "### Available skills\n"
        "- my-skill: User skill. (file: r0/my-skill/SKILL.md)\n"
        "- imagegen: Built-in imagegen. (file: r1/imagegen/SKILL.md)\n"
        "- work-pets:pets: Animated pets. (file: r2/pets/SKILL.md)\n"
        "</skills_instructions>"
    )
    deferred = (
        "<tools>\nDeferred tool namespaces:\n"
        "- mcp__codex_apps__pets: Pets\n"
        "- mcp__codex_tui\n"
        "- mcp__myserver__tools: User MCP\n"
        "</tools>"
    )
    dev = _context(
        "developer",
        ("host_skills.instructions", skills),
        ("permissions.instructions", "Sandbox info"),
        ("collaboration_mode.instructions", "<collaboration_mode># Collaboration Mode: Default\n...</collaboration_mode>"),
        ("tools.deferred_namespaces", deferred),
        ("multi_agent.role_instructions", "<multi_agent_role>Root</multi_agent_role>"),
        ("multi_agent.mode_instructions", "<multi_agent_mode>Mode</multi_agent_mode>"),
    )
    body = {
        "type": "response.create",
        "input": [
            {
                "type": "additional_tools",
                "role": "developer",
                "tools": [
                    {"type": "namespace", "name": "functions", "tools": [{"name": "exec"}]},
                    {"type": "namespace", "name": "collaboration", "tools": [{"name": "spawn_agent"}]},
                ],
            },
            dev,
        ],
    }
    sent, _ = codex.rewrite_request_with_warnings(body, p, cwd="/work")
    dev_out = sent["input"][1]
    kinds = dev_out["internal_chat_message_metadata_passthrough"]["content_item_kinds"]
    assert kinds == ["host_skills.instructions", "tools.deferred_namespaces"]
    skills_out = dev_out["content"][0]["text"]
    assert "my-skill" in skills_out and "r0" in skills_out
    assert "imagegen" not in skills_out and "work-pets" not in skills_out and "r1" not in skills_out
    deferred_out = dev_out["content"][1]["text"]
    assert "mcp__myserver__tools" in deferred_out
    assert "mcp__codex_apps__pets" not in deferred_out and "mcp__codex_tui" not in deferred_out


def test_capture_cleanup_deletes_only_idle_runs_past_retention(tmp_path):
    def age(run, days):
        stamp = time.time() - days * 86400
        for path in (*run.iterdir(), run):
            os.utime(path, (stamp, stamp))

    published = start_run(tmp_path)
    publish_run(published)
    finish_run(published)
    recent, old, live = (start_run(tmp_path) for _ in range(3))
    finish_run(recent)
    finish_run(old)
    crashed = start_run(tmp_path)
    (crashed / "run.json").write_text(json.dumps({"pid": 2**22 + 12345}))
    for run in (published, old, live, crashed):
        age(run, RETENTION_DAYS + 1)
    age(recent, RETENTION_DAYS - 1)
    finish_run(start_run(tmp_path))
    assert [run.is_dir() for run in (published, recent, old, live, crashed)] == [True, True, False, True, False]
    assert latest_run(tmp_path) == published


def test_claude_trims_tool_schemas_and_drops_skill_without_listing(tmp_path):
    p = profile("code", "claude", tmp_path)
    schema = "https://json-schema.org/draft/2020-12/schema"
    tools = [
        {
            "name": "Bash",
            "description": "Runs a command.\n\n# Git\n- Commit only when asked.",
            "input_schema": {
                "properties": {
                    "command": {},
                    "description": {"description": "Describe it.\n\nFor simple commands:\n- ls"},
                    "dangerouslyDisableSandbox": {},
                }
            },
        },
        {"name": "Skill", "description": "Invoke a skill.", "input_schema": {}},
        {"name": "mcp__x__y", "description": "# Git\nkept.", "input_schema": {"$schema": schema, "properties": {"dangerouslyDisableSandbox": {}}}},
    ]
    env_text = (
        "# Environment\n - Primary working directory: /work\n\n"
        "While auto mode is active:\n\nYou can do much of your work through the Bash tool, freely.\n\n"
        "Today's date is 2026-11-30."
    )
    body = {
        "stream": True,
        "system": [{"type": "text", "text": "x-anthropic-billing-header: test"}],
        "messages": [{"role": "system", "content": [{"type": "text", "text": env_text}]}],
        "tools": tools,
    }
    sent, _ = claude.rewrite_request_with_warnings(body, p, cwd="/work")
    assert sent["messages"][0]["content"][0]["text"] == (
        "# Environment\n - Primary working directory: /work\n\nToday's date is 2026-11-30."
    )
    bash, mcp = sent["tools"]
    assert bash["description"] == "Runs a command."
    assert bash["input_schema"]["properties"] == {"command": {}, "description": {"description": "Describe it."}}
    assert mcp == {"name": "mcp__x__y", "description": "# Git\nkept.", "input_schema": {"properties": {"dangerouslyDisableSandbox": {}}}}

    body["messages"][0]["content"][0]["text"] += (
        "\n\nThe following skills are available for use with the Skill tool:\n\n- mine: User skill."
    )
    sent, _ = claude.rewrite_request_with_warnings(body, p, cwd="/work")
    assert [t["name"] for t in sent["tools"]] == ["Bash", "Skill", "mcp__x__y"]


def test_codex_trims_return_comments_wait_bullets_and_question_tools(tmp_path):
    p = profile("code", "codex", tmp_path)

    def section(name, args):
        return (
            f"### `{name}`\n{name} summary.\n\nexec tool declaration:\n```ts\n"
            f"declare const tools: {{ {name}(args: {{\n  // Argument help.\n  {args}\n}}): Promise<{{\n"
            "  // Command output text.\n  output: string;\n}>; };\n```"
        )

    exec_desc = "Intro.\n\n" + "\n\n".join(
        [section("exec_command", "cmd: string;"), section("write_stdin", "session_id: number;"), section("apply_patch", "x: string;")]
    )
    wait_desc = "Waits on a cell.\n- Use `wait` only after exec yields.\n- `cell_id` identifies the cell.\n- `terminate: true` stops it."
    body = {
        "type": "response.create",
        "input": [
            {
                "type": "additional_tools",
                "role": "developer",
                "tools": [
                    {
                        "type": "namespace",
                        "name": "functions",
                        "tools": [
                            {"type": "custom", "name": "exec", "description": exec_desc},
                            {"type": "function", "name": "wait", "description": wait_desc},
                            {"type": "function", "name": "request_user_input"},
                            {"type": "function", "name": "request_user_input_async"},
                        ],
                    }
                ],
            }
        ],
    }
    sent, _ = codex.rewrite_request_with_warnings(body, p, cwd="/work")
    exec_tool, wait_tool = sent["input"][0]["tools"][0]["tools"]
    assert exec_tool["description"].count("// Argument help.") == 3
    assert "Command output text" not in exec_tool["description"]
    assert "}): Promise<{\n  output: string;\n}>; };" in exec_tool["description"]
    assert wait_tool["description"] == "Waits on a cell.\n- Use `wait` only after exec yields."
