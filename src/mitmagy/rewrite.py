"""Pure request-rewriting logic for agy's v1internal:streamGenerateContent payloads."""

from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any

from mitmagy.config import Profile

CHAT_TYPES = {"agent", "custom_agent"}

# Known built-in agy tools (CLI and Desktop). Tools outside this set are treated as MCP/external.
BUILTIN_TOOLS = {
    "read_file",
    "run_command",
    "manage_task",
    "update_steps",
    "update_focus",
    "send_message",
    "schedule",
    "invoke_subagent",
    "define_subagent",
    "manage_subagents",
    "write_file",
    "edit_file",
    "search_web",
    "run_workflow",
    "swarm",
    "ask_question",
    "list_plugin_accounts",
    "search_marketplace",
}

# Skills that only function when their backing tool is present.
TOOL_DEPENDENT_SKILLS: dict[str, set[str]] = {
    "swarm": {"swarm_monitor", "swarm_pane"},
    "run_workflow": {"run-workflow"},
    "schedule": {"automation"},
    "search_marketplace": {"ui-plugin-navigation"},
}

_RULE_RE = re.compile(r"<RULE\[(.+?)\]>\n(.*?)\n?</RULE\[\1\]>", re.S)
_SKILL_RE = re.compile(r"^- (\S+) \((.+?)\):.*$", re.M)
_TRAILING_METADATA_RE = re.compile(
    r"(?:\s*<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>[\s\S]*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>)*\s*$"
)
_USER_REQUEST_RE = re.compile(r"^<USER_REQUEST>\n([\s\S]*)\n</USER_REQUEST>$")
_WORK_EFFICIENTLY_NUDGE_RE = re.compile(
    r"\n*(?:The following is a <SYSTEM_MESSAGE> not actually sent by the user[^\n]*\n+)?"
    r"<SYSTEM_MESSAGE>\s*Reminder: work efficiently\.[\s\S]*?</SYSTEM_MESSAGE>\s*"
)
_ARTIFACT_SENTENCE = (
    " When creating an artifact, always provide ArtifactMetadata. "
    "When creating non-artifact files, do not provide it."
)


def extract_system_text(req: dict[str, Any]) -> str:
    parts = req.get("systemInstruction", {}).get("parts", [])
    return "".join(p.get("text", "") for p in parts if isinstance(p, dict))


def extract_rules(agy_prompt: str) -> list[tuple[str, str]]:
    """Extract `(label, body)` rule blocks from agy's system prompt, preserving order."""
    rules: list[tuple[str, str]] = []
    for match in _RULE_RE.finditer(agy_prompt):
        body = match.group(2).strip()
        if body:
            rules.append((match.group(1), body))
    return rules


def extract_skills(
    agy_prompt: str,
    *,
    dropped_tools: set[str],
    drop_skills: set[str],
    drop_builtin_skills: bool,
) -> list[str]:
    """Extract skill entries from agy's `<skills>` block, filtering out dropped ones."""
    if "Available skills:\n" not in agy_prompt:
        return []
    block = agy_prompt.partition("Available skills:\n")[2].partition("</skills>")[0]
    auto_dropped = set(drop_skills)
    for tool_name in dropped_tools:
        auto_dropped.update(TOOL_DEPENDENT_SKILLS.get(tool_name, ()))

    kept: list[str] = []
    for match in _SKILL_RE.finditer(block):
        skill_name, skill_path = match.group(1), match.group(2)
        if skill_name in auto_dropped:
            continue
        if drop_builtin_skills and "/builtin/skills/" in skill_path.replace("\\", "/"):
            continue
        kept.append(match.group(0))
    return kept


def extract_session_context(agy_prompt: str, *, fallback_cwd: str, conversation_id: str) -> dict[str, str]:
    """Parse working directory, active workspaces, and OS from agy's `<user_information>`."""
    user_info = agy_prompt.partition("<user_information>")[2].partition("</user_information>")[0]

    cwd = fallback_cwd
    if m := re.search(r"^Command Working Directory:\s*(.+)$", user_info, re.M):
        cwd = m.group(1).strip()

    os_name = ""
    if m := re.search(r"^The USER's OS version is\s+(.+?)\.?\s*$", user_info, re.M):
        os_name = m.group(1).strip()

    workspaces: list[str] = []
    if m := re.search(r"Active Workspaces:\n((?:- .+\n)+)", user_info):
        workspaces = [line[2:].strip() for line in m.group(1).splitlines() if line.startswith("- ")]

    session_lines = [f"Command Working Directory: {cwd}"]
    if len(workspaces) > 1 or (len(workspaces) == 1 and workspaces[0] != cwd):
        session_lines.append("Active Workspaces:")
        session_lines.extend(f"- {ws}" for ws in workspaces)
    if os_name:
        session_lines.append(f"OS: {os_name}")
    if conversation_id:
        session_lines.append(f"Conversation ID: {conversation_id}")

    return {
        "cwd": cwd,
        "os": os_name,
        "workspaces": "\n".join(f"- {ws}" for ws in workspaces),
        "conversation_id": conversation_id,
        "session_info": "\n".join(session_lines),
    }


def trim_tool_schema(tool: dict[str, Any]) -> dict[str, Any]:
    """Remove unused ArtifactMetadata parameters and artifact wording from file tools."""
    name = tool.get("name")
    if name not in ("write_file", "edit_file"):
        return tool
    cleaned = copy.deepcopy(tool)
    params = cleaned.get("parameters")
    if isinstance(params, dict):
        props = params.get("properties")
        if isinstance(props, dict):
            props.pop("ArtifactMetadata", None)
    if name == "write_file" and isinstance(cleaned.get("description"), str):
        cleaned["description"] = cleaned["description"].replace(_ARTIFACT_SENTENCE, "")
    return cleaned


def filter_tools(
    tools: list[dict[str, Any]],
    profile: Profile,
) -> tuple[list[dict[str, Any]], set[str]]:
    """Filter and optionally trim tool declarations. Returns `(new_tools, dropped_names)`."""
    if profile.strip_tools:
        dropped = {
            f["name"]
            for group in tools
            for f in group.get("functionDeclarations", [])
            if isinstance(f, dict) and "name" in f
        }
        return [], dropped

    keep_set = set(profile.keep_tools) if profile.keep_tools is not None else None
    drop_set = set(profile.drop_tools)
    dropped: set[str] = set()
    new_groups: list[dict[str, Any]] = []

    for group in tools:
        if "functionDeclarations" not in group:
            new_groups.append(group)
            continue
        kept_decls = []
        for decl in group["functionDeclarations"]:
            name = decl.get("name", "")
            is_external = name not in BUILTIN_TOOLS
            if name in drop_set:
                dropped.add(name)
                continue
            if is_external and not profile.keep_mcp_tools and (keep_set is None or name not in keep_set):
                dropped.add(name)
                continue
            if keep_set is not None and name not in keep_set and not (is_external and profile.keep_mcp_tools):
                dropped.add(name)
                continue
            kept_decls.append(trim_tool_schema(decl) if profile.trim_tool_schemas else decl)
        if kept_decls:
            new_groups.append({**group, "functionDeclarations": kept_decls})

    return new_groups, dropped


def unwrap_user_request(text: str) -> str:
    """Return user text without `<USER_REQUEST>` wrapper and trailing agy metadata blocks."""
    stripped = _TRAILING_METADATA_RE.sub("", text)
    if match := _USER_REQUEST_RE.match(stripped):
        return match.group(1)
    return text


def strip_work_efficiently_nudge(text: str) -> str:
    """Remove agy's repeated work-efficiently reminder while preserving other system messages."""
    cleaned = _WORK_EFFICIENTLY_NUDGE_RE.sub("", text)
    return cleaned.rstrip() if cleaned != text else text


def _load_template(profile: Profile) -> str:
    if profile.system_prompt is not None:
        return profile.system_prompt
    if profile.system_file is not None:
        return Path(profile.system_file).expanduser().read_text()
    return ""


def _render_system_prompt(
    agy_prompt: str,
    profile: Profile,
    *,
    cwd: str,
    conversation_id: str,
    dropped_tools: set[str],
) -> str | None:
    if profile.system_mode == "strip":
        text = _load_template(profile)
        if profile.system_append:
            text = f"{text}\n\n{profile.system_append}" if text else profile.system_append
        return text or None

    if profile.system_mode == "passthrough":
        text = agy_prompt
        if profile.system_append:
            text = f"{text}\n\n{profile.system_append}" if text else profile.system_append
        return text or None

    # system_mode == "replace"
    template = _load_template(profile)
    ctx = extract_session_context(agy_prompt, fallback_cwd=cwd, conversation_id=conversation_id)

    skills_lines: list[str] = []
    if profile.include_skills:
        skills_lines = extract_skills(
            agy_prompt,
            dropped_tools=dropped_tools,
            drop_skills=set(profile.drop_skills),
            drop_builtin_skills=profile.drop_builtin_skills,
        )
    skills_text = "\n".join(skills_lines)
    skills_section = (
        "<skills>\n"
        "If a skill seems relevant to your current task, you MUST read its `SKILL.md` instructions before proceeding.\n"
        'When viewing these skill files, always use the exact path provided in the "Available skills" list below.\n\n'
        f"Available skills:\n{skills_text}\n</skills>\n"
        if skills_lines
        else ""
    )

    rules_blocks = [body for _, body in extract_rules(agy_prompt)] if profile.include_rules else []
    rules_text = "\n\n".join(rules_blocks)
    rules_section = f"\n<additional_guidelines>\n{rules_text}\n</additional_guidelines>" if rules_text else ""

    replacements = {
        "{cwd}": ctx["cwd"],
        "{os}": ctx["os"],
        "{workspaces}": ctx["workspaces"],
        "{conversation_id}": ctx["conversation_id"],
        "{session_info}": ctx["session_info"],
        "{skills}": skills_text,
        "{skills_section}": skills_section,
        "{rules}": rules_text,
        "{rules_section}": rules_section,
    }
    rendered = template
    for placeholder, value in replacements.items():
        if placeholder in rendered:
            rendered = rendered.replace(placeholder, value)

    if rules_section and "{rules_section}" not in template and "{rules}" not in template:
        rendered = rendered.rstrip("\n") + rules_section

    if profile.system_append:
        rendered = f"{rendered.rstrip()}\n\n{profile.system_append}"

    return rendered.strip() or None


def _rewrite_contents(contents: list[dict[str, Any]], profile: Profile) -> list[dict[str, Any]]:
    rewritten: list[dict[str, Any]] = []
    for msg in contents:
        role = msg.get("role")
        parts = msg.get("parts")
        if not isinstance(parts, list):
            rewritten.append(msg)
            continue

        new_parts = []
        for part in parts:
            if not isinstance(part, dict):
                new_parts.append(part)
                continue

            if role == "user" and isinstance(part.get("text"), str):
                text = part["text"]
                if profile.strip_system_messages == "all" and "<SYSTEM_MESSAGE>" in text:
                    continue
                if profile.unwrap_user_messages:
                    text = unwrap_user_request(text)
                if profile.strip_system_messages == "nudges":
                    text = strip_work_efficiently_nudge(text)
                    if not text:
                        continue
                new_parts.append({**part, "text": text})
            elif profile.strip_system_messages == "nudges" and isinstance(part.get("functionResponse"), dict):
                fr = part["functionResponse"]
                resp = fr.get("response")
                if isinstance(resp, dict) and isinstance(resp.get("output"), str) and "<SYSTEM_MESSAGE>" in resp["output"]:
                    cleaned_output = strip_work_efficiently_nudge(resp["output"])
                    new_parts.append({
                        **part,
                        "functionResponse": {**fr, "response": {**resp, "output": cleaned_output}},
                    })
                else:
                    new_parts.append(part)
            else:
                new_parts.append(part)

        if new_parts:
            rewritten.append({**msg, "parts": new_parts})
    return rewritten


def rewrite_request(body: dict[str, Any], profile: Profile, *, cwd: str) -> dict[str, Any]:
    """Rewrite a v1internal:streamGenerateContent request body according to `profile`."""
    result = copy.deepcopy(body)
    req = result.get("request")
    if not isinstance(req, dict):
        return result

    is_noop = (
        profile.system_mode == "passthrough"
        and not profile.strip_tools
        and not profile.drop_tools
        and profile.keep_tools is None
        and profile.keep_mcp_tools
        and not profile.trim_tool_schemas
        and not profile.unwrap_user_messages
        and profile.strip_system_messages == "none"
        and not profile.system_append
    )
    if is_noop:
        return result

    # 1. Tools first so dropped tools inform dependent skill filtering.
    dropped_tools: set[str] = set()
    if profile.strip_tools:
        _, dropped_tools = filter_tools(req.get("tools", []), profile)
        req.pop("tools", None)
        req.pop("toolConfig", None)
    elif "tools" in req:
        new_tools, dropped_tools = filter_tools(req["tools"], profile)
        if new_tools:
            req["tools"] = new_tools
        else:
            req.pop("tools", None)
            req.pop("toolConfig", None)

    # 2. System instruction.
    agy_prompt = extract_system_text(req)
    conversation_id = str(req.get("labels", {}).get("cascade_id", ""))
    new_system = _render_system_prompt(
        agy_prompt,
        profile,
        cwd=cwd,
        conversation_id=conversation_id,
        dropped_tools=dropped_tools,
    )
    if new_system is None:
        req.pop("systemInstruction", None)
    else:
        req["systemInstruction"] = {"parts": [{"text": new_system}]}

    # 3. Conversation contents.
    if isinstance(req.get("contents"), list):
        req["contents"] = _rewrite_contents(req["contents"], profile)

    return result
