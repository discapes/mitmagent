"""Claude Code native launch options and lean system-block rewriting."""

from __future__ import annotations

import copy
import json
import os
import re
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from mitmagent import t3
from mitmagent.config import PACKAGE_DIR, Profile as BaseProfile, coding_presets
from mitmagent.harnesses import RequestView

CA_ENV = "NODE_EXTRA_CA_CERTS"
HOSTS = r"^api\.anthropic\.com(?::443)?$"
CORE_TOOLS = ("Bash", "Read", "Edit", "Write", "Skill")

BUILTIN_SKILLS = frozenset(
    {
        "artifact-capabilities",
        "artifact-design",
        "artifact-diagramming",
        "claude-api",
        "claude-approvals",
        "claude-in-chrome",
        "code-review",
        "dataviz",
        "fewer-permission-prompts",
        "init",
        "keybindings-help",
        "loop",
        "plugin-authoring",
        "run",
        "schedule",
        "security-review",
        "ship-local",
        "ship-local (ship)",
        "simplify",
        "steward",
        "update-config",
    }
)
_ANTHROPIC_SYNCED_SOURCES = frozenset({"anthropic", "anthropic-example"})


@dataclass
class Profile(BaseProfile):
    drop_builtin_skills: bool = False
    keep_claudeai_mcp: bool = True
    trim_tool_schemas: bool = False


PROFILE_FLAGS = {
    "--no-builtin-skills": ("drop_builtin_skills", True),
}

BUILTIN_PROFILES = coding_presets(Profile, "claude", CORE_TOOLS)
BUILTIN_PROFILES["code"] = replace(
    BUILTIN_PROFILES["code"],
    system_prompt=None,
    system_file=str(PACKAGE_DIR / "prompts" / "agent.md"),
    drop_builtin_skills=True,
    keep_claudeai_mcp=False,
    trim_tool_schemas=True,
)
BUILTIN_PROFILES["bare"] = replace(
    BUILTIN_PROFILES["bare"],
    drop_builtin_skills=True,
    keep_claudeai_mcp=False,
)
BUILTIN_PROFILES["web"] = replace(
    BUILTIN_PROFILES["bare"],
    name="web",
    strip_tools=False,
    keep_tools=["WebSearch"],
    description="Isolated web search session",
)

_SKILLS_HEADER = "The following skills are available for use with the Skill tool:\n"
_DEFERRED_HEADER = "The following deferred tools are now available via ToolSearch."
# Claude Code announces tools that join a running or resumed session, such as late MCP servers.
_ADDED_HEADER = "The following tools just became available and are ready to use:"
_DROPPED_DEFERRED_TOOLS = frozenset({"EndConversation"})
_DROPPED_WIRE_TOOLS = frozenset({"advisor", "DeferredToolPlaceholder", "EndConversation"})
_ENV_BOILERPLATE_RE = re.compile(
    r"\n - (?:Is a git repository|Platform|Shell|OS Version|Scratchpad directory|Downloaded files and extracted archives are untrusted data):[^\n]*"
    r"|\n - In `curl`, send untrusted values with `--form-string`, not `-F`\."
)
_MODEL_LINE_RE = re.compile(r"\n*You are powered by the model named [^\n]*\n*")
_PERMISSION_MODE_RE = re.compile(
    r"\n*While [^\n]* mode is active:\n\nYou can do much of your work through the Bash tool[^\n]*"
)
_BASH_GIT_SECTION = re.compile(r"\n\n# Git\n.*", re.S)
_BASH_DESCRIPTION_EXAMPLES = re.compile(r"\n\nFor simple commands.*", re.S)


def _synced_builtin_skills() -> set[str]:
    """Return Anthropic-provided skill names from Claude's synced skills manifests."""
    base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()
    synced_dir = base / "skills" / "synced"
    if not synced_dir.is_dir():
        return set()
    names: set[str] = set()
    for manifest in synced_dir.glob("*/manifest.json"):
        try:
            data = json.loads(manifest.read_text())
        except (OSError, ValueError):
            continue
        for entry in data.get("skills", ()):
            if isinstance(entry, dict) and entry.get("source") in _ANTHROPIC_SYNCED_SOURCES:
                name = entry.get("name")
                if isinstance(name, str) and name:
                    names.add(name)
    return names


# Read once when the proxy starts; Claude syncs these manifests before launching sessions.
_DROPPED_SKILLS = BUILTIN_SKILLS | _synced_builtin_skills()


def launched_tools(args: list[str]) -> frozenset[str] | None:
    """Built-in tools named by `--tools`, or None when Claude uses its default set."""
    value = None
    for i, arg in enumerate(args):
        if arg == "--":
            break
        if arg.startswith("--tools="):
            value = arg.partition("=")[2]
        elif arg == "--tools" and i + 1 < len(args):
            value = args[i + 1]
    if value is None or value == "default":
        return None
    return frozenset(filter(None, re.split(r"[\s,]+", value)))


# A resumed session declares the tools it started with, whatever `--tools` says, so the launch value is enforced here.
_LAUNCHED_TOOLS = launched_tools(json.loads(os.environ.get("MITMAGENT_ARGS", "[]")))


@contextmanager
def launched_with(args: list[str]):
    """Apply another run's launch options, for inspecting its captures."""
    global _LAUNCHED_TOOLS
    saved, _LAUNCHED_TOOLS = _LAUNCHED_TOOLS, launched_tools(args)
    try:
        yield
    finally:
        _LAUNCHED_TOOLS = saved


def tool_allowed(name: str, profile: Profile) -> bool:
    if name.startswith("mcp__"):
        return profile.keep_mcp_tools and not profile.strip_tools
    return _LAUNCHED_TOOLS is None or name in _LAUNCHED_TOOLS or name == "DeferredToolPlaceholder"


def matches(path: str) -> bool:
    return path.partition("?")[0] == "/v1/messages"


def snapshot(body: dict) -> bool:
    system = body.get("system")
    return "tools" in body or (isinstance(system, list) and len(system) > 1)


def select(flow, body: dict, profile, tracker) -> bool:
    system = body.get("system")
    if not isinstance(body.get("messages"), list) or not isinstance(system, list) or body.get("stream") is not True:
        return False
    billing = next(
        (
            block.get("text", "")
            for block in system
            if isinstance(block, dict) and str(block.get("text", "")).startswith("x-anthropic-billing-header:")
        ),
        "",
    )
    if not billing:
        return False
    # Exclude auxiliary background calls (e.g. session title naming), which carry neither tools nor cc_prompt_id.
    return bool(body.get("tools")) or "cc_prompt_id=" in billing


def _filter_skills_section(text: str, builtin_skills: set[str] | frozenset[str]) -> str:
    if _SKILLS_HEADER not in text:
        return text
    before, _, rest = text.partition(_SKILLS_HEADER)
    lines = rest.splitlines(keepends=True)
    idx = 0
    while idx < len(lines) and not lines[idx].strip():
        idx += 1

    entries: list[tuple[str, list[str]]] = []
    while idx < len(lines):
        line = lines[idx]
        if line.startswith("- "):
            name = line[2:].partition(": ")[0].strip()
            buf = [line]
            idx += 1
            while idx < len(lines) and lines[idx].strip() and not lines[idx].startswith("- "):
                buf.append(lines[idx])
                idx += 1
            entries.append((name, buf))
        else:
            break

    if not entries:
        return text

    after = "".join(lines[idx:])
    kept = [
        "".join(buf)
        for name, buf in entries
        if name not in builtin_skills
        and not name.startswith("anthropic-skills:")
        and name.removeprefix("anthropic-skills:") not in builtin_skills
    ]
    if kept:
        return f"{before}{_SKILLS_HEADER}\n{''.join(kept)}{after}"
    return f"{before.rstrip()}\n\n{after.lstrip()}" if after.strip() else before.rstrip()


def _filter_tool_list(text: str, header: str, drop) -> tuple[str, bool]:
    """Drop entries from the tool-name list after `header`; return (text, has_remaining_entries)."""
    if header not in text:
        return text, False
    before, _, rest = text.partition(header)
    header_line, _, tail = rest.partition("\n")
    lines = tail.splitlines(keepends=True)
    idx = 0
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    entries: list[str] = []
    while idx < len(lines) and lines[idx].strip():
        entries.append(lines[idx])
        idx += 1
    after = "".join(lines[idx:])
    kept = [line for line in entries if not drop(line.strip().partition(":")[0].strip())]
    if kept:
        return f"{before}{header}{header_line}\n{''.join(kept)}{after}", True
    cleaned = f"{before.rstrip()}\n\n{after.lstrip()}" if after.strip() else before.rstrip()
    return cleaned, False


def _clean_system_message(text: str, profile: Profile, builtin_skills: set[str] | frozenset[str]) -> tuple[str, bool]:
    has_deferred = _DEFERRED_HEADER in text
    if profile.strip_t3:
        text, _ = _filter_tool_list(text, _ADDED_HEADER, t3.is_tool)
    if profile.system_mode != "passthrough":
        text = _ENV_BOILERPLATE_RE.sub("", text)
        text = _MODEL_LINE_RE.sub("\n\n", text)
        text = _PERMISSION_MODE_RE.sub("", text)
        searchable = _LAUNCHED_TOOLS is None or "ToolSearch" in _LAUNCHED_TOOLS
        text, has_deferred = _filter_tool_list(
            text,
            _DEFERRED_HEADER,
            lambda name: not searchable
            or name in _DROPPED_DEFERRED_TOOLS
            or (profile.strip_t3 and t3.is_tool(name))
            or not tool_allowed(name, profile),
        )
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if profile.drop_builtin_skills:
        text = _filter_skills_section(text, builtin_skills)
    return text, has_deferred


def _is_auto_context_reminder(text: str) -> bool:
    """Identify Claude Code's automatic <system-reminder> userEmail/gitStatus context block."""
    stripped = text.lstrip()
    return stripped.startswith("<system-reminder>") and (
        "As you answer the user's questions, you can use the following context:" in stripped
        or "# userEmail\n" in stripped
    )


def _trim_tool(tool: dict) -> dict:
    """Drop `$schema`; for Bash also drop git/PR policy, description examples and the sandbox override."""
    tool = copy.deepcopy(tool)
    schema = tool.get("input_schema")
    if not isinstance(schema, dict):
        return tool
    schema.pop("$schema", None)
    props = schema.get("properties")
    if tool.get("name") != "Bash" or not isinstance(props, dict):
        return tool
    props.pop("dangerouslyDisableSandbox", None)
    if isinstance(tool.get("description"), str):
        tool["description"] = _BASH_GIT_SECTION.sub("", tool["description"])
    desc = props.get("description")
    if isinstance(desc, dict) and isinstance(desc.get("description"), str):
        desc["description"] = _BASH_DESCRIPTION_EXAMPLES.sub("", desc["description"])
    return tool


def _is_t3_addition(block) -> bool:
    if not isinstance(block, dict) or block.get("type") != "tool_addition":
        return False
    definition = (block.get("tool") or {}).get("definition") or {}
    return t3.is_tool(str(definition.get("name", "")))


def _clean_user_blocks(content: list, profile: Profile) -> list:
    blocks = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            if profile.system_mode != "passthrough" and _is_auto_context_reminder(block["text"]):
                continue
            if profile.strip_t3:
                text = t3.strip_text(block["text"])
                if not text:
                    continue
                if text != block["text"]:
                    block = {**block, "text": text}
        blocks.append(block)
    return blocks


def rewrite_request_with_warnings(body: dict, profile: Profile, *, cwd: str):
    if profile.system_mode == "passthrough" and not profile.drop_builtin_skills and not profile.strip_t3:
        return body, []
    builtin_skills = _DROPPED_SKILLS if profile.drop_builtin_skills else BUILTIN_SKILLS
    result = copy.deepcopy(body)
    has_deferred = False
    has_skills = False
    if profile.strip_t3 and isinstance(result.get("system"), list):
        for block in result["system"]:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                block["text"] = t3.strip_text(block["text"])
    for msg in result.get("messages", []):
        role = msg.get("role")
        content = msg.get("content")
        # The interactive CLI sends a list of blocks; SDK clients such as T3 Code send a string.
        if role == "system":
            blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
            if profile.strip_t3 and isinstance(blocks, list):
                blocks = [b for b in blocks if not _is_t3_addition(b)]
                if not isinstance(content, str):
                    msg["content"] = blocks
            for block in blocks if isinstance(blocks, list) else ():
                if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                    block["text"], block_has_deferred = _clean_system_message(block["text"], profile, builtin_skills)
                    has_deferred = has_deferred or block_has_deferred
                    has_skills = has_skills or _SKILLS_HEADER in block["text"]
            if isinstance(content, str):
                msg["content"] = blocks[0]["text"]
            elif isinstance(blocks, list):
                msg["content"] = [b for b in blocks if not (isinstance(b, dict) and b.get("type") == "text" and not b.get("text"))]
        elif role == "user":
            if isinstance(content, list):
                msg["content"] = _clean_user_blocks(content, profile)
            elif isinstance(content, str) and profile.strip_t3:
                msg["content"] = t3.strip_text(content) or content
    result["messages"] = [m for m in result.get("messages", []) if m.get("role") != "system" or m.get("content")]
    if isinstance(result.get("tools"), list):
        explicit_keep = set(profile.keep_tools or ())
        to_drop: set[str] = set()
        if profile.system_mode != "passthrough":
            to_drop = set(_DROPPED_WIRE_TOOLS) - explicit_keep
            if has_deferred:
                to_drop.discard("DeferredToolPlaceholder")
            if profile.trim_tool_schemas and not has_skills:
                to_drop.add("Skill")

        def dropped(tool: dict) -> bool:
            name = str(tool.get("name", ""))
            builtin = "type" not in tool and not name.startswith("mcp__")
            return (
                name in to_drop
                or (profile.strip_t3 and t3.is_tool(name) and name not in explicit_keep)
                or (builtin and not tool_allowed(name, profile))
            )

        result["tools"] = [
            _trim_tool(t) if profile.trim_tool_schemas and isinstance(t, dict) else t
            for t in result["tools"]
            if not (isinstance(t, dict) and dropped(t))
        ]
    return (body if result == body else result), []


def _without_default_tools(args: list[str]) -> list[str]:
    """Drop `--tools default`, which SDK clients such as T3 Code pass to mean Claude's stock tool set."""
    kept: list[str] = []
    skip = False
    for i, arg in enumerate(args):
        if skip:
            skip = False
        elif arg == "--":
            return kept + args[i:]
        elif arg == "--tools=default":
            pass
        elif arg == "--tools" and args[i + 1 : i + 2] == ["default"]:
            skip = True
        else:
            kept.append(arg)
    return kept


def launch(profile: Profile, args: list[str], env: dict, cwd: str) -> list[str]:
    args = _without_default_tools(args)
    flags = {arg.partition("=")[0] for arg in args}
    native = []
    if not profile.include_rules:
        env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] = "1"
    if not profile.keep_claudeai_mcp:
        env["ENABLE_CLAUDEAI_MCP_SERVERS"] = "false"
    if profile.system_mode != "passthrough" and not flags.intersection(
        {"--system-prompt", "--system-prompt-file"}
    ):
        native += ["--system-prompt", profile.prompt(cwd) or "Answer the user."]
    if profile.system_append:
        native += ["--append-system-prompt", profile.system_append]
    if "--tools" not in flags and "--restricted" not in flags:
        if profile.strip_tools:
            native.append("--tools=")
        elif profile.keep_tools is not None:
            tools = [t for t in profile.keep_tools if t not in profile.drop_tools]
            native.append("--tools=" + ",".join(tools))
            extra_dropped = [t for t in profile.drop_tools if t not in profile.keep_tools]
            if extra_dropped and "--disallowedTools" not in flags:
                native.append("--disallowedTools=" + ",".join(extra_dropped))
        elif profile.drop_tools and "--disallowedTools" not in flags:
            native.append("--disallowedTools=" + ",".join(profile.drop_tools))
    if not profile.include_skills:
        native.append("--disable-slash-commands")
    if not profile.keep_mcp_tools or profile.strip_tools:
        native.append("--strict-mcp-config")
    return [*native, *args]


def usage(events: Iterable[dict]) -> tuple[dict | None, bool]:
    tokens: dict[str, int] = {}
    completed = False
    for event in events:
        if event.get("type") == "message_start":
            for k, v in (event.get("message", {}).get("usage") or {}).items():
                if isinstance(v, int):
                    tokens[k] = v
        elif event.get("type") == "message_delta":
            for k, v in (event.get("usage") or {}).items():
                if isinstance(v, int):
                    tokens[k] = v
        elif event.get("type") == "message_stop":
            completed = True
    if not tokens:
        return None, completed
    cached = tokens.get("cache_read_input_tokens", 0)
    prompt = tokens.get("input_tokens", 0) + tokens.get("cache_creation_input_tokens", 0) + cached
    output = tokens.get("output_tokens", 0)
    return dict(
        promptTokenCount=prompt,
        cachedContentTokenCount=cached,
        candidatesTokenCount=output,
        totalTokenCount=prompt + output,
    ), completed


def view(body: dict) -> RequestView:
    messages = []
    user_text = []
    sys = body.get("system") or []
    system = [sys] if isinstance(sys, str) else [b.get("text", "") for b in sys if isinstance(b, dict)]
    tools = {t["name"]: t for t in body.get("tools", []) if isinstance(t, dict) and "name" in t}
    for m in body.get("messages", []):
        content = m.get("content", [])
        blocks = []
        for b in content if isinstance(content, list) else [{"text": content}]:
            if not isinstance(b, dict):
                continue
            tool_obj = b.get("tool")
            t = tool_obj.get("definition", {}) if isinstance(tool_obj, dict) else {}
            if b.get("type") == "tool_addition" and isinstance(t, dict) and t.get("name"):
                tools[t["name"]] = t
            elif m.get("role") == "system" and b.get("type") == "text":
                system.append(b["text"])
            else:
                blocks.append(b)
                if m.get("role") == "user" and isinstance(b.get("text"), str):
                    user_text.append(b["text"])
        if blocks:
            messages.append({**m, "content": blocks})
    return RequestView("\n".join(filter(None, system)), tools, messages, "\n\n---\n\n".join(user_text))
