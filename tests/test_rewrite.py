from __future__ import annotations

import copy

from mitmagy.config import BUILTIN_PROFILES, Profile
from mitmagy.rewrite import (
    extract_rules,
    extract_skills,
    rewrite_request,
    strip_work_efficiently_nudge,
    trim_tool_schema,
    unwrap_user_request,
)

SAMPLE_SYSTEM_PROMPT = """<identity>
You are Antigravity.
</identity>
<artifacts>
Huge artifact instructions...
</artifacts>
<slash_commands>
/goal /boost /swarm
</slash_commands>
<skills>
Available skills:
- my-skill (/home/user/.gemini/config/skills/my-skill/SKILL.md): Custom user skill.
- antigravity-guide (/home/user/.gemini/antigravity-cli/builtin/skills/antigravity_guide/SKILL.md): Builtin guide.
- swarm_pane (/home/user/.gemini/antigravity-cli/builtin/skills/swarm_pane/SKILL.md): Swarm UI helper.
- run-workflow (/home/user/.gemini/antigravity-cli/builtin/skills/run-workflow/SKILL.md): Workflow runner.
- automation (/home/user/.gemini/antigravity-cli/builtin/skills/automation/SKILL.md): Scheduled automation.
</skills>
<user_rules>
<RULE[user_global]>
Always write simple code.
</RULE[user_global]>
<RULE[/work/repo/AGENTS.md]>
Run pytest before committing.
</RULE[/work/repo/AGENTS.md]>
</user_rules>
<user_information>
The USER's OS version is linux.
Active Workspaces:
- /work/repo
- /work/shared
Command Working Directory: /work/repo
Conversation ID: conv-123
</user_information>"""


def _make_request(*, system_text: str = SAMPLE_SYSTEM_PROMPT, user_text: str | None = None) -> dict:
    if user_text is None:
        user_text = (
            "<USER_REQUEST>\nFix the bug in parser.py\n</USER_REQUEST>\n"
            "<ADDITIONAL_METADATA>\nThe current local time is: 2026-01-01T00:00:00+00:00.\n</ADDITIONAL_METADATA>\n"
            "<USER_SETTINGS_CHANGE>\nThe user changed setting `Model Selection`.\n</USER_SETTINGS_CHANGE>"
        )
    return {
        "project": "example-project",
        "model": "gemini-4-neon-medium",
        "requestType": "agent",
        "request": {
            "contents": [
                {"role": "user", "parts": [{"text": user_text}]},
            ],
            "systemInstruction": {"role": "user", "parts": [{"text": system_text}]},
            "tools": [
                {
                    "functionDeclarations": [
                        {"name": "read_file", "description": "Read a file.", "parameters": {"type": "OBJECT", "properties": {"Path": {"type": "STRING"}}}},
                        {
                            "name": "write_file",
                            "description": (
                                "Create a new file. When creating an artifact, always provide ArtifactMetadata. "
                                "When creating non-artifact files, do not provide it."
                            ),
                            "parameters": {
                                "type": "OBJECT",
                                "properties": {
                                    "Path": {"type": "STRING"},
                                    "Content": {"type": "STRING"},
                                    "ArtifactMetadata": {"type": "OBJECT", "description": "Artifact metadata"},
                                },
                                "required": ["Path", "Content"],
                            },
                        },
                        {
                            "name": "edit_file",
                            "description": "Edit a file.",
                            "parameters": {
                                "type": "OBJECT",
                                "properties": {
                                    "Path": {"type": "STRING"},
                                    "Target": {"type": "STRING"},
                                    "Replacement": {"type": "STRING"},
                                    "ArtifactMetadata": {"type": "OBJECT", "description": "Artifact metadata"},
                                },
                                "required": ["Path", "Target", "Replacement"],
                            },
                        },
                        {"name": "run_command", "description": "Run shell command.", "parameters": {"type": "OBJECT", "properties": {}}},
                        {"name": "schedule", "description": "Schedule cron.", "parameters": {"type": "OBJECT", "properties": {}}},
                        {"name": "swarm", "description": "Swarm tool.", "parameters": {"type": "OBJECT", "properties": {}}},
                        {"name": "run_workflow", "description": "Workflow tool.", "parameters": {"type": "OBJECT", "properties": {}}},
                        {"name": "update_steps", "description": "Checklist.", "parameters": {"type": "OBJECT", "properties": {}}},
                        {"name": "mcp_postgres_query", "description": "Run SQL.", "parameters": {"type": "OBJECT", "properties": {}}},
                    ]
                }
            ],
            "labels": {"cascade_id": "conv-123"},
        },
    }


def test_code_profile_rewrites_prompt_tools_and_messages():
    body = _make_request()
    original_snapshot = copy.deepcopy(body)
    out = rewrite_request(body, BUILTIN_PROFILES["code"], cwd="/fallback")

    assert body == original_snapshot

    req = out["request"]
    sys_text = req["systemInstruction"]["parts"][0]["text"]
    assert "<artifacts>" not in sys_text
    assert "<slash_commands>" not in sys_text
    assert "Command Working Directory: /work/repo" in sys_text
    assert "- /work/shared" in sys_text
    assert "Conversation ID: conv-123" in sys_text
    assert "Always write simple code." in sys_text
    assert "Run pytest before committing." in sys_text

    assert "my-skill" in sys_text
    assert "antigravity-guide" in sys_text
    assert "swarm_pane" not in sys_text
    assert "run-workflow" not in sys_text
    assert "automation" not in sys_text

    decls = {f["name"]: f for f in req["tools"][0]["functionDeclarations"]}
    assert set(decls) == {"read_file", "write_file", "edit_file", "run_command", "mcp_postgres_query"}
    assert "ArtifactMetadata" not in decls["write_file"]["parameters"]["properties"]
    assert "ArtifactMetadata" not in decls["edit_file"]["parameters"]["properties"]
    assert "ArtifactMetadata" not in decls["write_file"]["description"]

    assert req["contents"][0]["parts"][0]["text"] == "Fix the bug in parser.py"


def test_code_profile_works_with_no_rules_and_no_skills():
    minimal_sys = "<identity>Antigravity</identity>\n<user_information>\nCommand Working Directory: /tmp/ws\n</user_information>"
    body = _make_request(system_text=minimal_sys)
    out = rewrite_request(body, BUILTIN_PROFILES["code"], cwd="/tmp/ws")
    sys_text = out["request"]["systemInstruction"]["parts"][0]["text"]
    assert "<skills>" not in sys_text
    assert "<additional_guidelines>" not in sys_text
    assert "Command Working Directory: /tmp/ws" in sys_text


def test_no_mcp_drops_external_tools_even_without_keep_tools():
    profile = Profile.from_dict(BUILTIN_PROFILES["code"].to_dict())
    profile.keep_mcp_tools = False
    out = rewrite_request(_make_request(), profile, cwd="/work/repo")
    names = {f["name"] for f in out["request"]["tools"][0]["functionDeclarations"]}
    assert "mcp_postgres_query" not in names
    assert "read_file" in names


def test_unwrap_preserves_literal_closing_tag_inside_user_prompt():
    prompt = (
        "<USER_REQUEST>\nFix the </USER_REQUEST> regex in rewrite.py\n</USER_REQUEST>\n"
        "<ADDITIONAL_METADATA>\nThe current local time is: 2026-01-01T00:00:00+00:00.\n</ADDITIONAL_METADATA>"
    )
    assert unwrap_user_request(prompt) == "Fix the </USER_REQUEST> regex in rewrite.py"


def test_nudge_stripping_preserves_background_task_system_messages():
    nudge = (
        "Command output:\n200\n\n"
        "The following is a <SYSTEM_MESSAGE> not actually sent by the user. "
        "It is provided by the system as important information to pay attention to.\n\n"
        "<SYSTEM_MESSAGE>\nReminder: work efficiently. In this turn, issue in parallel...\n</SYSTEM_MESSAGE>"
    )
    assert strip_work_efficiently_nudge(nudge) == "Command output:\n200"

    task_done = "<SYSTEM_MESSAGE>\nBackground task 123 completed with exit code 0.\n</SYSTEM_MESSAGE>"
    assert strip_work_efficiently_nudge(task_done) == task_done


def test_nudge_stripped_from_function_response_in_code_mode():
    body = _make_request()
    body["request"]["contents"].append(
        {
            "role": "model",
            "parts": [
                {
                    "functionResponse": {
                        "name": "run_command",
                        "response": {
                            "output": (
                                "ok\n\nThe following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
                                "<SYSTEM_MESSAGE>\nReminder: work efficiently. Batch your calls.\n</SYSTEM_MESSAGE>"
                            )
                        },
                    }
                }
            ],
        }
    )
    out = rewrite_request(body, BUILTIN_PROFILES["code"], cwd="/work/repo")
    assert out["request"]["contents"][1]["parts"][0]["functionResponse"]["response"]["output"] == "ok"


def test_bare_profile_strips_everything_and_supports_custom_system():
    body = _make_request()
    body["request"]["contents"].append(
        {"role": "user", "parts": [{"text": "<SYSTEM_MESSAGE>Internal notice</SYSTEM_MESSAGE>"}]}
    )
    bare = Profile.from_dict(BUILTIN_PROFILES["bare"].to_dict())
    out = rewrite_request(body, bare, cwd="/work/repo")
    req = out["request"]
    assert "systemInstruction" not in req
    assert "tools" not in req
    assert "toolConfig" not in req
    assert len(req["contents"]) == 1
    assert req["contents"][0]["parts"][0]["text"] == "Fix the bug in parser.py"

    bare.system_prompt = "You are terse."
    out_with_sys = rewrite_request(body, bare, cwd="/work/repo")
    assert out_with_sys["request"]["systemInstruction"] == {"parts": [{"text": "You are terse."}]}


def test_passthrough_profile_leaves_request_identical():
    body = _make_request()
    out = rewrite_request(body, BUILTIN_PROFILES["passthrough"], cwd="/work/repo")
    assert out == body


def test_keep_tools_allowlist_preserves_mcp_by_default():
    profile = Profile(
        name="review",
        system_mode="replace",
        system_prompt="Review in {cwd}",
        keep_tools=["read_file"],
        keep_mcp_tools=True,
    )
    out = rewrite_request(_make_request(), profile, cwd="/work/repo")
    names = [f["name"] for f in out["request"]["tools"][0]["functionDeclarations"]]
    assert names == ["read_file", "mcp_postgres_query"]

    profile.keep_mcp_tools = False
    out_no_mcp = rewrite_request(_make_request(), profile, cwd="/work/repo")
    names_no_mcp = [f["name"] for f in out_no_mcp["request"]["tools"][0]["functionDeclarations"]]
    assert names_no_mcp == ["read_file"]


def test_drop_builtin_skills_option():
    kept = extract_skills(
        SAMPLE_SYSTEM_PROMPT,
        dropped_tools={"swarm"},
        drop_skills=set(),
        drop_builtin_skills=True,
    )
    assert len(kept) == 1
    assert kept[0].startswith("- my-skill ")


def test_extract_rules_preserves_order():
    rules = extract_rules(SAMPLE_SYSTEM_PROMPT)
    assert [label for label, _ in rules] == ["user_global", "/work/repo/AGENTS.md"]


def test_trim_tool_schema_leaves_unrelated_tools_untouched():
    tool = {"name": "read_file", "description": "Read", "parameters": {"type": "OBJECT", "properties": {"Path": {}}}}
    assert trim_tool_schema(tool) == tool
