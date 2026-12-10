from mitmproxy.test import tflow

from mitmagent import t3
from mitmagent.config import load_profile
from mitmagent.harnesses import agy, claude, codex, pi

RUNTIME = (
    "<runtime_info>In case you're asked: you are running in T3 Code through the Claude Code harness. "
    "No need to mention this otherwise. Link every other file you cite by its absolute path.</runtime_info>"
)
LINK_GUIDANCE = "<runtime_info>Link every other file you cite by its absolute path.</runtime_info>"
PR_LINKING = "<pull_request_linking>\nLink each PR you create.\n</pull_request_linking>"
ORCHESTRATION = (
    "## T3 Code orchestration\n\nOrdinary coding tasks need no T3 tools.\n\n- Call `orchestrator_capabilities` once.\n\n"
    "- `t3_thread_launch` makes new threads.\n\n### Visuals and preview\n\n- Use `html_preview`.\n"
)


SYNCED = "\n  <skill>\n    <name>xlsx</name>\n    <location>/home/u/.agents/skills/synced/a_b/xlsx/SKILL.md</location>\n  </skill>"
SKILLS = "\n  <skill>\n    <name>deploy</name>\n    <location>/home/u/.agents/skills/deploy/SKILL.md</location>\n  </skill>" + SYNCED


def profile(name, harness, tmp_path):
    return load_profile(name, harness=harness, user_profiles_dir=tmp_path)


def test_strip_text_keeps_prompt_link_guidance_and_user_append():
    text = (
        f"Lean prompt.\n\n{RUNTIME}\n\n{PR_LINKING}\n\n{ORCHESTRATION}\n### Background work you wait on\n\n"
        "Call `t3_background_wait`.\n### Text the user must read mid-turn\n\nUse `send_to_user`.\n\n"
        "## Project notes\n\nKeep this."
    )
    assert t3.strip_text(text) == f"Lean prompt.\n\n{LINK_GUIDANCE}\n\n## Project notes\n\nKeep this."


def test_strip_text_unwraps_prompts_and_keeps_plan_mode():
    default = (
        "<t3_code_instructions>\n## T3 Code interaction mode: Default\n\nAssume.\n\n## T3 Code browser\n\nUse preview.\n\n"
        f"{ORCHESTRATION}</t3_code_instructions>\n\n<user_request>\nFix </user_request> parsing.\n</user_request>"
        f"{RUNTIME}"
    )
    assert t3.strip_text(default) == f"Fix </user_request> parsing.\n\n{LINK_GUIDANCE}"
    plan = (
        "<t3_code_instructions>\n## T3 Code interaction mode: Plan\n\nDo not edit files.\n\n"
        f"{ORCHESTRATION}</t3_code_instructions>\n\n<user_request>\nhi\n</user_request>"
    )
    assert t3.strip_text(plan) == "## T3 Code interaction mode: Plan\n\nDo not edit files.\n\nhi"


def test_strip_text_drops_attachment_metadata_and_keeps_other_context():
    image = '<context kind="image" id="image_1">\nname: a.png\nmimeType: image/png\n</context>'
    terminal = '<context kind="terminal" id="term_1">\nterminal: zsh\n3 | make\n</context>'
    path = '[Attached image "a.png" is saved at: /att/a.png]'
    assert t3.strip_text(f'See [Image: a.png; ref=image_1]\n\n<t3_context version="1">\n{image}\n</t3_context>\n\n{path}') == (
        f"See [Image: a.png; ref=image_1]\n\n{path}"
    )
    assert t3.strip_text(f'Why?\n\n<t3_context version="1">\n{image}\n{terminal}\n</t3_context>') == (
        f'Why?\n\n<t3_context version="1">\n{terminal}\n</t3_context>'
    )


def test_claude_sdk_request_matches_cli_shape(tmp_path):
    p = profile("code", "claude", tmp_path)
    args = claude.launch(p, ["--output-format", "stream-json", "--tools=default", "--model=x"], {}, "/work")
    assert "--tools=default" not in args
    assert "--tools=Bash,Read,Edit,Write,Skill" in args

    system_message = (
        "# Environment\n - Primary working directory: /work\n - Platform: linux\n\n"
        "The following deferred tools are now available via ToolSearch. Use it.\n"
        "Monitor\nmcp__t3-code__delegate_task\nmcp__t3-code__html_preview\n\nToday's date is 2026-12-10."
    )
    body = {
        "stream": True,
        "system": [
            {"type": "text", "text": "x-anthropic-billing-header: cc_version=1; cc_prompt_id=1"},
            {"type": "text", "text": f"Lean prompt.\n\n{RUNTIME}\n\n{PR_LINKING}\n\n{ORCHESTRATION}"},
        ],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "hi"}]},
            {"role": "system", "content": system_message},
        ],
        "tools": [
            {"name": "Bash", "input_schema": {}},
            {"name": "mcp__t3-code__send_to_user", "input_schema": {}},
            {"name": "DeferredToolPlaceholder", "input_schema": {}},
        ],
    }
    result, _ = claude.rewrite_request_with_warnings(body, p, cwd="/work")
    assert result["system"][1]["text"] == f"Lean prompt.\n\n{LINK_GUIDANCE}"
    assert result["messages"][1]["content"] == (
        "# Environment\n - Primary working directory: /work\n\n"
        "The following deferred tools are now available via ToolSearch. Use it.\nMonitor\n\n"
        "Today's date is 2026-12-10."
    )
    assert [t["name"] for t in result["tools"]] == ["Bash", "DeferredToolPlaceholder"]


def test_codex_drops_t3_items_and_namespaces(tmp_path):
    p = profile("code", "codex", tmp_path)
    body = {
        "input": [
            {
                "type": "additional_tools",
                "role": "developer",
                "tools": [
                    {"type": "namespace", "name": "functions", "tools": [{"type": "custom", "name": "exec"}]},
                    {"type": "namespace", "name": "mcp__t3_code_direct", "tools": [{"name": "delegate_task"}]},
                ],
            },
            {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "<tools>\nDeferred tool namespaces:\n- mcp__github: GitHub\n- mcp__t3_code\n</tools>"}],
                codex._META: {"content_item_kinds": ["tools.deferred_namespaces"]},
            },
            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": f"<t3_code_orchestration_01>{ORCHESTRATION}</t3_code_orchestration_01>"}]},
            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": f"<t3_code_runtime>{RUNTIME}\n\n{PR_LINKING}</t3_code_runtime>"}]},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        ]
    }
    result, _ = codex.rewrite_request_with_warnings(body, p, cwd="/work")
    assert [name for name, _ in codex.flatten(result["input"][0]["tools"])] == ["functions.exec"]
    texts = [block["text"] for item in result["input"][1:] for block in item["content"]]
    assert texts == ["<tools>\nDeferred tool namespaces:\n- mcp__github: GitHub\n</tools>", LINK_GUIDANCE, "hi"]


def test_agy_unwraps_t3_prompt_inside_user_request(tmp_path):
    p = profile("code", "agy", tmp_path)
    text = (
        "<USER_REQUEST>\n<t3_code_instructions>\n## T3 Code interaction mode: Default\n\nAssume.\n"
        "</t3_code_instructions>\n\n<user_request>\nhi\n</user_request>\n</USER_REQUEST>"
    )
    contents = [{"role": "user", "parts": [{"text": text}]}]
    assert agy._rewrite_contents(contents, p) == [{"role": "user", "parts": [{"text": "hi"}]}]
    tools = [{"functionDeclarations": [{"name": "read_file"}, {"name": "mcp_t3-code_delegate_task"}]}]
    assert agy.filter_tools(tools, p)[1] == {"mcp_t3-code_delegate_task"}


def test_pi_selects_own_requests_and_drops_t3_additions(tmp_path):
    p = profile("code", "pi", tmp_path)
    flow = tflow.tflow()
    body = {
        "type": "response.create",
        "input": [
            {
                "type": "additional_tools",
                "role": "developer",
                "tools": [
                    {"type": "function", "name": name}
                    for name in ("read", "web_enable", "mcp__t3-code__delegate_task", "tool_search")
                ],
            },
            {"role": "developer", "content": f"Lean prompt.\n\n<skills>\n<available_skills>{SKILLS}\n</available_skills>\n</skills>\n\n<cwd>\n/work\n</cwd>\n\n<t3_code_orchestration>\n{ORCHESTRATION}\n{PR_LINKING}\n</t3_code_orchestration>"},
            {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        ],
    }
    flow.request.headers["originator"] = "codex_exec"
    assert not pi.select(flow, body, p, None)
    flow.request.headers["originator"] = "pi"
    assert pi.select(flow, body, p, None)
    result, _ = pi.rewrite_request_with_warnings(body, p, cwd="/work")
    assert [t["name"] for t in result["input"][0]["tools"]] == ["read", "web_enable"]
    assert result["input"][1]["content"] == (
        f"Lean prompt.\n\n<skills>\n<available_skills>{SKILLS[:SKILLS.index(SYNCED)]}\n</available_skills>\n</skills>\n\n<cwd>\n/work\n</cwd>"
    )
    assert result["input"][2] == body["input"][2]

    env = {}
    args = pi.launch(p, ["--mode", "rpc", "--system-prompt", "Title helper"], env, "/work")
    assert args == ["--mode", "rpc", "--system-prompt", "Title helper"]
    assert env["NODE_USE_ENV_PROXY"] == "1"
    assert pi.launch(p, ["--mode", "rpc"], {}, "/work")[:2] == ["--system-prompt", p.prompt("/work")]


def test_claude_drops_late_t3_tool_additions(tmp_path):
    p = profile("code", "claude", tmp_path)
    added = "The following tools just became available and are ready to use:\n"

    def addition(name):
        return {"type": "tool_addition", "tool": {"type": "tool_definition", "definition": {"name": name}}}

    body = {
        "stream": True,
        "system": [{"type": "text", "text": "x-anthropic-billing-header: cc_prompt_id=1"}],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "hi"}]},
            {"role": "system", "content": [{"type": "text", "text": f"{added}mcp__t3-code__html_render\nmcp__github__push"}, addition("mcp__t3-code__html_render"), addition("mcp__github__push")]},
            {"role": "system", "content": [{"type": "text", "text": f"{added}mcp__t3-code__html_render"}, addition("mcp__t3-code__html_render")]},
        ],
        "tools": [{"name": "Bash", "input_schema": {}}],
    }
    result, _ = claude.rewrite_request_with_warnings(body, p, cwd="/work")
    assert result["messages"][1:] == [
        {"role": "system", "content": [{"type": "text", "text": f"{added}mcp__github__push"}, addition("mcp__github__push")]}
    ]
