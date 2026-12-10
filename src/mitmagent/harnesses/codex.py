"""OpenAI Responses requests, including Codex's incremental WebSocket transport."""

from __future__ import annotations

import copy
import json
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace

from mitmagent import t3
from mitmagent.alerts import Alert
from mitmagent.config import PACKAGE_DIR, Profile as BaseProfile, coding_presets
from mitmagent.harnesses import RequestView

CA_ENV = "CODEX_CA_CERTIFICATE"
HOSTS = r"^(?:chatgpt\.com|api\.openai\.com)(?::443)?$"
CORE_TOOLS = (
    "exec",
    "wait",
    "exec_command",
    "write_stdin",
    "apply_patch",
    "shell",
    "shell_command",
    "view_image",
    "tool_search",
)


@dataclass
class Profile(BaseProfile):
    trim_tool_schemas: bool = False
    drop_builtin_skills: bool = False
    keep_builtin_apps: bool = True


PROFILE_FLAGS = {
    "--no-builtin-skills": ("drop_builtin_skills", True),
}

BUILTIN_PROFILES = coding_presets(Profile, "codex", CORE_TOOLS)
BUILTIN_PROFILES["code"] = replace(
    BUILTIN_PROFILES["code"],
    system_prompt=None,
    system_file=str(PACKAGE_DIR / "prompts" / "codex.md"),
    trim_tool_schemas=True,
    drop_builtin_skills=True,
    keep_builtin_apps=False,
)
BUILTIN_PROFILES["bare"] = replace(
    BUILTIN_PROFILES["bare"],
    drop_builtin_skills=True,
    keep_builtin_apps=False,
)

_META = "internal_chat_message_metadata_passthrough"
_NESTED = re.compile(r"^### `(\w+)`\n(.*?^declare const tools:.*?^```)", re.M | re.S)
_ROOT_LINE_RE = re.compile(r"^- `(r\d+)` = `(.+)`$")
_SKILL_ROOT_REF_RE = re.compile(r"\(file:\s*(r\d+)/([^)]+)\)")
_BUILTIN_SKILL_ROOT_MARKERS = ("/skills/.system", "/plugins/cache/openai-curated-remote")
_BUILTIN_DEFERRED_PREFIXES = ("mcp__codex_apps__", "mcp__codex_tui")
_COMMENT_LINE_RE = re.compile(r"^[ \t]*//[^\n]*\n", re.M)
# `wait` bullets that repeat its parameter descriptions.
_WAIT_PARAM_BULLETS_RE = re.compile(r"\n- `(?:cell_id|yield_time_ms|max_tokens|terminate)\b[^\n]*")
_ENV_STRIP_TAGS_RE = re.compile(r"\n?\s*<(?:filesystem|shell|timezone)>[\s\S]*?</(?:filesystem|shell|timezone)>")


def matches(path: str) -> bool:
    return path.partition("?")[0] in ("/backend-api/codex/responses", "/v1/responses")


def tool_allowed(name: str, profile: Profile) -> bool:
    """Apply `_tools` to a flattened name such as `functions.exec` or `mcp__github.push`."""
    external = name.startswith(("mcp__", "mcp."))
    alias = name.removeprefix("functions.") if name.startswith("functions.") else ""
    namespace = name.rpartition(".")[0]
    return namespace not in profile.drop_tools and profile.allows_tool(name, external=external, alias=alias)


def select(flow, body: dict, profile, tracker) -> bool:
    if not isinstance(body.get("input"), list) or body.get("type", "response.create") != "response.create":
        return False
    # Other API clients launched by shell tools can inherit the same HTTPS proxy.
    # Embedding apps such as T3 Code rename the originator, and the proxy inherits that setting.
    headers = flow.request.headers
    origin = headers.get("originator") or headers.get("user-agent", "").partition("/")[0]
    override = os.environ.get("CODEX_INTERNAL_ORIGINATOR_OVERRIDE")
    if "codex" not in origin.lower() and not (override and origin == override):
        return False
    metadata = body.get("client_metadata", {})
    raw = metadata.get("x-codex-turn-metadata") or headers.get("x-codex-turn-metadata")
    if raw:
        try:
            kind = json.loads(raw).get("request_kind")
        except (ValueError, AttributeError):
            return False
        if kind not in (None, "turn", "prewarm"):
            return False
    return True


def launch(profile: Profile, args: list[str], env: dict, cwd: str) -> list[str]:
    # An already running daemon owns its environment, including its HTTPS proxy.
    if any(arg == "--remote" or arg.startswith("--remote=") for arg in args):
        return args
    return args if "--no-daemon" in args else ["--no-daemon", *args]


def snapshot(body: dict) -> bool:
    return body.get("generate") is not False and (
        "tools" in body
        or "instructions" in body
        or any(
            item.get("type") == "additional_tools"
            or "model.base_instructions" in item.get(_META, {}).get("content_item_kinds", [])
            for item in body["input"]
        )
    )


def _strip_return_comments(section: str) -> str:
    """Drop field comments from a signature's return type; the argument comments stay."""
    args, sep, returns = section.partition("): Promise<{")
    return args + sep + _COMMENT_LINE_RE.sub("", returns) if sep else section


def _compact_exec(description: str, include_discovery: bool) -> str:
    # Keep the actual signatures supplied by this build. Discovery still exposes MCP tools.
    sections = {match[1]: _strip_return_comments(match[0]) for match in _NESTED.finditer(description)}
    if not {"exec_command", "apply_patch", "write_stdin"} <= sections.keys():
        return description
    intro = (
        "Run JavaScript in a fresh async isolate. Call await tools.NAME(args) and text(result) "
        "to return output. Use image(result.image_url) for view_image. Use functions.wait after a yielded cell."
    )
    if include_discovery:
        intro += " Search ALL_TOOLS by name or description for additional tools."
    return "\n\n".join(
        [
            intro,
            *(
                sections[k]
                for k in ("exec_command", "write_stdin", "apply_patch", "view_image")
                if k in sections
            ),
        ]
    )


def _filter_host_skills(text: str) -> str | None:
    """Drop built-in .system and openai-curated-remote plugin skills while keeping user skills."""
    if "### Skill roots\n" not in text or "### Available skills\n" not in text:
        return text
    header, _, rest = text.partition("### Skill roots\n")
    roots_section, _, skills_tail = rest.partition("### Available skills\n")

    root_lines: list[tuple[str, str, str]] = []
    builtin_aliases: set[str] = set()
    for line in roots_section.splitlines():
        m = _ROOT_LINE_RE.match(line.strip())
        if not m:
            continue
        alias, path = m.group(1), m.group(2)
        normalized = path.replace("\\", "/")
        if any(marker in normalized for marker in _BUILTIN_SKILL_ROOT_MARKERS):
            builtin_aliases.add(alias)
        root_lines.append((alias, path, line))

    if not builtin_aliases and "synced/" not in skills_tail:
        return text

    skills_body, sep, closing = skills_tail.partition("</skills_instructions>")
    kept_skills: list[str] = []
    used_aliases: set[str] = set()
    for line in skills_body.splitlines():
        if not line.startswith("- "):
            continue
        m = _SKILL_ROOT_REF_RE.search(line)
        if m and (m.group(1) in builtin_aliases or m.group(2).startswith("synced/")):
            continue
        if m:
            used_aliases.add(m.group(1))
        kept_skills.append(line)

    if not kept_skills:
        return None

    kept_roots = [line for alias, _, line in root_lines if alias not in builtin_aliases and alias in used_aliases]
    parts = [header.rstrip("\n")]
    if kept_roots:
        parts.append("### Skill roots\n" + "\n".join(kept_roots))
    parts.append("### Available skills\n" + "\n".join(kept_skills))
    out = "\n".join(parts)
    if sep:
        out += "\n</skills_instructions>" + closing
    return out


def _filter_deferred_namespaces(text: str, prefixes: tuple[str, ...]) -> str | None:
    """Drop deferred namespaces with the given prefixes while keeping the user's MCP namespaces."""
    lines = text.splitlines()
    kept_entries: list[str] = []
    prefix_lines: list[str] = []
    suffix_lines: list[str] = []
    seen_entry = False
    for line in lines:
        if line.startswith("- "):
            seen_entry = True
            name = line[2:].partition(":")[0].strip()
            if name.startswith(prefixes):
                continue
            kept_entries.append(line)
        elif not seen_entry:
            prefix_lines.append(line)
        else:
            suffix_lines.append(line)
    if not seen_entry:
        return text
    if not kept_entries:
        return None
    return "\n".join([*prefix_lines, *kept_entries, *suffix_lines])


def flatten(tools: list, prefix: str = ""):
    for tool in tools:
        name = tool.get("name") or tool.get("type", "")
        if tool.get("type") == "namespace":
            yield from flatten(tool["tools"], prefix + name + ".")
        else:
            yield prefix + name, tool


def _tools(tools: list, profile: Profile, prefix: str = "") -> list:
    kept = []
    for tool in tools:
        name = tool.get("name") or tool.get("type", "")
        qualified = prefix + name
        if profile.strip_t3 and t3.is_tool(name):
            continue
        if tool.get("type") == "namespace":
            if qualified in profile.drop_tools:
                continue
            nested = _tools(tool["tools"], profile, qualified + ".")
            if nested:
                kept.append({**tool, "tools": nested})
            continue
        external = (
            name.startswith("mcp__") or qualified.startswith(("mcp__", "mcp.")) or tool.get("type") == "mcp"
        )
        alias = name if prefix == "functions." else ""
        if not profile.allows_tool(qualified, external=external, alias=alias):
            continue
        if profile.trim_tool_schemas and qualified in ("exec", "functions.exec"):
            tool = {**tool, "description": _compact_exec(tool.get("description", ""), profile.keep_mcp_tools)}
        elif profile.trim_tool_schemas and qualified in ("wait", "functions.wait"):
            tool = {**tool, "description": _WAIT_PARAM_BULLETS_RE.sub("", tool.get("description", ""))}
        kept.append(tool)
    return kept


def _message(item: dict, profile: Profile, cwd: str, *, has_collaboration: bool) -> bool:
    """Edit only labeled harness blocks and keep the parallel provenance arrays aligned."""
    meta = item.get(_META, {})
    kinds = meta.get("content_item_kinds", [])
    blocks = item.get("content")
    if not isinstance(blocks, list):
        return True
    labeled = len(kinds) == len(blocks)
    t3_prefixes = ("mcp__t3_code",) if profile.strip_t3 else ()
    keep = []
    for i, (kind, block) in enumerate(zip(kinds if labeled else [None] * len(blocks), blocks)):
        if profile.strip_t3 and isinstance(block.get("text"), str):
            block["text"] = t3.strip_text(block["text"])
            if not block["text"]:
                continue
        if kind == "model.base_instructions" and item.get("role") == "developer":
            prompt = profile.render(block.get("text", ""), cwd)
            if not prompt:
                continue
            block["text"] = prompt
        elif kind == "agents_md.instructions" and not profile.include_rules:
            continue
        elif kind == "host_skills.instructions":
            if not profile.include_skills:
                continue
            if profile.drop_builtin_skills and isinstance(block.get("text"), str):
                filtered = _filter_host_skills(block["text"])
                if not filtered:
                    continue
                block["text"] = filtered
        elif profile.system_mode != "passthrough" and kind in (
            "plugins.recommendations",
            "permissions.instructions",
        ):
            continue
        elif (
            profile.system_mode != "passthrough"
            and kind == "environments.environment_context"
            and isinstance(block.get("text"), str)
        ):
            block["text"] = _ENV_STRIP_TAGS_RE.sub("", block["text"])
        elif (
            profile.system_mode != "passthrough"
            and not has_collaboration
            and kind in ("multi_agent.role_instructions", "multi_agent.mode_instructions")
        ):
            continue
        elif (
            profile.system_mode != "passthrough"
            and kind == "collaboration_mode.instructions"
            and isinstance(block.get("text"), str)
            and "# Collaboration Mode: Default" in block["text"]
        ):
            continue
        elif kind == "tools.deferred_namespaces":
            if not profile.keep_mcp_tools:
                continue
            prefixes = (*(() if profile.keep_builtin_apps else _BUILTIN_DEFERRED_PREFIXES), *t3_prefixes)
            if prefixes and isinstance(block.get("text"), str):
                filtered = _filter_deferred_namespaces(block["text"], prefixes)
                if not filtered:
                    continue
                block["text"] = filtered
        keep.append(i)
    if len(keep) != len(blocks):
        item["content"] = [blocks[i] for i in keep]
        for key in ("content_item_kinds", "content_item_metadata") if labeled else ():
            if key in meta:
                if len(meta[key]) != len(blocks):
                    raise ValueError(f"misaligned Codex {key}")
                meta[key] = [meta[key][i] for i in keep]
    return bool(keep)


def rewrite_request_with_warnings(body: dict, profile: Profile, *, cwd: str) -> tuple[dict, list[Alert]]:
    if (
        profile.system_mode == "passthrough"
        and not profile.system_append
        and profile.keep_tools is None
        and not profile.strip_tools
        and not profile.drop_tools
        and profile.keep_mcp_tools
        and profile.include_rules
        and profile.include_skills
        and not profile.trim_tool_schemas
        and not profile.drop_builtin_skills
        and profile.keep_builtin_apps
        and not profile.strip_t3
    ):
        return body, []
    result = copy.deepcopy(body)
    if isinstance(result.get("instructions"), str):
        result["instructions"] = profile.render(result["instructions"], cwd)
    kept_tool_names: set[str] = set()
    if "tools" in result:
        result["tools"] = _tools(result["tools"], profile)
        kept_tool_names.update(name for name, _ in flatten(result["tools"]))

    # Filter tool declarations first so message filtering knows whether collaboration tools remain.
    for item in result["input"]:
        if item.get("type") == "additional_tools" and item.get("role", "developer") == "developer":
            item["tools"] = _tools(item["tools"], profile)
            kept_tool_names.update(name for name, _ in flatten(item["tools"]))

    has_collaboration = any(name.startswith("collaboration.") for name in kept_tool_names)

    items = []
    for item in result["input"]:
        if item.get("type") == "additional_tools" and item.get("role", "developer") == "developer":
            if not item["tools"]:
                continue
        elif item.get("type") == "message" and not _message(item, profile, cwd, has_collaboration=has_collaboration):
            continue
        items.append(item)
    result["input"] = items
    warnings = []
    if profile.system_mode != "passthrough" and any(i.get("type") == "additional_tools" for i in body["input"]):
        if (
            "instructions" not in body
            and not any(
                "model.base_instructions" in i.get(_META, {}).get("content_item_kinds", [])
                for i in body["input"]
            )
            and any(i.get("role") == "developer" and i.get("type") == "message" for i in body["input"])
        ):
            warnings.append(
                Alert(
                    "unknown_prompt_layout",
                    "Codex base instructions were not identified",
                    "The unrecognized context was preserved. Inspect the captured request.",
                )
            )
    if (
        profile.keep_tools
        and not profile.strip_tools
        and snapshot(body)
        and view(body).tools
        and not view(result).tools
    ):
        warnings.append(
            Alert(
                "empty_tool_selection",
                "No matching Codex tools",
                "Check the available tool names with mitmagent stats codex.",
            )
        )
    return result, warnings


def usage(events: Iterable[dict]) -> tuple[dict | None, bool]:
    for event in events:
        if event.get("type") == "response.completed":
            u = event.get("response", {}).get("usage")
            if not u:
                return None, True
            reasoning = (u.get("output_tokens_details") or {}).get("reasoning_tokens", 0)
            return dict(
                promptTokenCount=u["input_tokens"],
                cachedContentTokenCount=(u.get("input_tokens_details") or {}).get("cached_tokens", 0),
                candidatesTokenCount=u["output_tokens"] - reasoning,
                thoughtsTokenCount=reasoning,
                totalTokenCount=u["total_tokens"],
            ), True
    return None, False


def view(body: dict) -> RequestView:
    messages = []
    user_text = []
    system = [body.get("instructions", "")]
    tools = dict(flatten(body.get("tools", [])))
    for item in body.get("input", []):
        if item.get("type") == "additional_tools":
            tools.update(flatten(item["tools"]))
        elif item.get("role") in ("developer", "system") and isinstance(item.get("content"), str):
            system.append(item["content"])
        elif item.get("role") in ("developer", "system") and isinstance(item.get("content"), list):
            system.extend(b.get("text", "") for b in item["content"])
        else:
            messages.append(item)
            if item.get("role") == "user":
                content = item.get("content", [])
                user_text.extend(
                    [content] if isinstance(content, str) else [b["text"] for b in content if "text" in b]
                )
    return RequestView("\n".join(filter(None, system)), tools, messages, "\n\n---\n\n".join(user_text))
