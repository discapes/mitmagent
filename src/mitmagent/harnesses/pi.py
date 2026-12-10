"""Pi over the OpenAI/ChatGPT Responses API: native launch options and T3 Code cleanup."""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, replace

from mitmagent import t3
from mitmagent.alerts import Alert
from mitmagent.config import PACKAGE_DIR, Profile as BaseProfile, coding_presets
from mitmagent.harnesses import codex

CA_ENV = "NODE_EXTRA_CA_CERTS"
HOSTS = codex.HOSTS
CORE_TOOLS = ("read", "bash", "edit", "write")


@dataclass
class Profile(BaseProfile):
    drop_builtin_skills: bool = False


PROFILE_FLAGS = {
    "--no-builtin-skills": ("drop_builtin_skills", True),
}

BUILTIN_PROFILES = coding_presets(Profile, "pi", CORE_TOOLS)
# Pi loads only the tools the user configured, so the code profile keeps them and removes T3's.
BUILTIN_PROFILES["code"] = replace(
    BUILTIN_PROFILES["code"],
    system_prompt=None,
    system_file=str(PACKAGE_DIR / "prompts" / "agent.md"),
    keep_tools=None,
    drop_builtin_skills=True,
)
_SKILL_RE = re.compile(r"\n[ \t]*<skill>\n(?:(?!</skill>)[\s\S])*</skill>")
# Claude Code syncs Anthropic's built-in skills into the shared skills directory.
_SYNCED_SKILL_PATH = "/skills/synced/"

matches = codex.matches
usage = codex.usage
view = codex.view


def select(flow, body: dict, profile, tracker) -> bool:
    if not isinstance(body.get("input"), list) or body.get("type", "response.create") != "response.create":
        return False
    headers = flow.request.headers
    return headers.get("originator") == "pi" or headers.get("user-agent", "").startswith("pi/")


def snapshot(body: dict) -> bool:
    return any(item.get("type") == "additional_tools" or item.get("role") == "developer" for item in body["input"])


def _clean_text(text: str, profile: Profile, role: str) -> str:
    if profile.drop_builtin_skills and role == "developer":
        text = _SKILL_RE.sub(lambda m: "" if _SYNCED_SKILL_PATH in m[0] else m[0], text)
    return t3.strip_text(text) if profile.strip_t3 else text


def _clean_content(item: dict, profile: Profile) -> bool:
    """Clean a message's text; return whether anything remains."""
    content = item.get("content")
    role = item.get("role", "")
    if isinstance(content, str):
        item["content"] = _clean_text(content, profile, role)
        return bool(item["content"])
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                block["text"] = _clean_text(block["text"], profile, role)
        item["content"] = [b for b in content if not (isinstance(b, dict) and b.get("text") == "")]
        return bool(item["content"])
    return True


def _tools(tools: list, profile: Profile) -> list:
    names = [str(tool.get("name", "")) for tool in tools]
    # T3's bridge activates pi's deferred-tool search for its own tools.
    from_t3 = profile.strip_t3 and any(t3.is_tool(name) for name in names)
    return [
        tool
        for tool, name in zip(tools, names)
        if not (profile.strip_t3 and t3.is_tool(name))
        and not (from_t3 and name == "tool_search" and name not in (profile.keep_tools or ()))
        and profile.allows_tool(name, external=name.startswith("mcp__"))
    ]


def rewrite_request_with_warnings(body: dict, profile: Profile, *, cwd: str) -> tuple[dict, list[Alert]]:
    result = copy.deepcopy(body)
    if isinstance(result.get("tools"), list):
        result["tools"] = _tools(result["tools"], profile)
    items = []
    for item in result["input"]:
        if item.get("type") == "additional_tools" and isinstance(item.get("tools"), list):
            item["tools"] = _tools(item["tools"], profile)
        elif item.get("role") in ("developer", "user") and not _clean_content(item, profile):
            continue
        items.append(item)
    result["input"] = items
    return (body if result == body else result), []


def tool_allowed(name: str, profile: Profile) -> bool:
    return profile.allows_tool(name, external=name.startswith("mcp__"))


def _has_flag(args: list[str], *names: str) -> bool:
    return any(arg.partition("=")[0] in names for arg in args)


def launch(profile: Profile, args: list[str], env: dict, cwd: str) -> list[str]:
    # Node's fetch and WebSocket clients use HTTPS_PROXY only with this set.
    env["NODE_USE_ENV_PROXY"] = "1"
    native = []
    if profile.system_mode != "passthrough" and not _has_flag(args, "--system-prompt"):
        native += ["--system-prompt", profile.prompt(cwd) or "Answer the user."]
    if profile.system_append and not _has_flag(args, "--append-system-prompt"):
        native += ["--append-system-prompt", profile.system_append]
    if not profile.include_rules:
        native.append("--no-context-files")
    if not profile.include_skills:
        native.append("--no-skills")
    if profile.strip_tools:
        native.append("--no-tools")
    elif profile.keep_tools is not None and not _has_flag(args, "--tools"):
        native += ["--tools", ",".join(t for t in profile.keep_tools if t not in profile.drop_tools)]
    if not profile.keep_mcp_tools:
        native.append("--no-mcp")
    return [*native, *args]
