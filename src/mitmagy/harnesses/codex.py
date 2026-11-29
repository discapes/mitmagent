"""OpenAI Responses requests, including Codex's incremental WebSocket transport."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Iterable

from mitmagy.alerts import Alert
from mitmagy.config import Profile
from mitmagy.harnesses import RequestView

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
    "request_user_input",
    "request_user_input_async",
    "tool_search",
)
_META = "internal_chat_message_metadata_passthrough"
_NESTED = re.compile(r"^### `(\w+)`\n(.*?^declare const tools:.*?^```)", re.M | re.S)


def matches(path: str) -> bool:
    return path.partition("?")[0] in ("/backend-api/codex/responses", "/v1/responses")


def select(flow, body: dict, profile, tracker) -> bool:
    if not isinstance(body.get("input"), list) or body.get("type", "response.create") != "response.create":
        return False
    # Other API clients launched by shell tools can inherit the same HTTPS proxy.
    headers = flow.request.headers
    origin = headers.get("originator") or headers.get("user-agent", "").partition("/")[0]
    if "codex" not in origin.lower():
        return False
    metadata = body.get("client_metadata", {})
    raw = metadata.get("x-codex-turn-metadata") or headers.get("x-codex-turn-metadata")
    if raw:
        try:
            turn = json.loads(raw)
            if turn.get("thread_source") not in (None, "user"):
                return False
            kind = turn.get("request_kind")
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


def _compact_exec(description: str, include_discovery: bool) -> str:
    # Keep the actual signatures supplied by this build. Discovery still exposes MCP tools.
    sections = {match[1]: match[0] for match in _NESTED.finditer(description)}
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
        kept.append(tool)
    return kept


def _message(item: dict, profile: Profile, cwd: str) -> bool:
    """Edit only labeled harness blocks and keep the parallel provenance arrays aligned."""
    meta = item.get(_META, {})
    kinds = meta.get("content_item_kinds", [])
    blocks = item.get("content")
    if not kinds or not isinstance(blocks, list) or len(kinds) != len(blocks):
        return True
    keep = []
    for i, (kind, block) in enumerate(zip(kinds, blocks)):
        if kind == "model.base_instructions" and item.get("role") == "developer":
            prompt = profile.render(block.get("text", ""), cwd)
            if not prompt:
                continue
            block["text"] = prompt
        elif kind == "agents_md.instructions" and not profile.include_rules:
            continue
        elif kind == "host_skills.instructions" and not profile.include_skills:
            continue
        elif profile.system_mode != "passthrough" and kind == "plugins.recommendations":
            continue
        elif kind == "tools.deferred_namespaces" and not profile.keep_mcp_tools:
            continue
        keep.append(i)
    if len(keep) != len(blocks):
        item["content"] = [blocks[i] for i in keep]
        for key in ("content_item_kinds", "content_item_metadata"):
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
    ):
        return body, []
    result = copy.deepcopy(body)
    if "instructions" in result:
        result["instructions"] = profile.render(result["instructions"], cwd)
    if "tools" in result:
        result["tools"] = _tools(result["tools"], profile)
    items = []
    for item in result["input"]:
        if item.get("type") == "additional_tools" and item.get("role", "developer") == "developer":
            item["tools"] = _tools(item["tools"], profile)
            if not item["tools"]:
                continue
        elif item.get("type") == "message" and not _message(item, profile, cwd):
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
                "Check the available tool names with mitmagy stats --harness codex.",
            )
        )
    return result, warnings


def usage(events: Iterable[dict]) -> tuple[dict | None, bool]:
    for event in events:
        if event.get("type") == "response.completed":
            u = event["response"].get("usage")
            if not u:
                return None, True
            reasoning = u.get("output_tokens_details", {}).get("reasoning_tokens", 0)
            return dict(
                promptTokenCount=u["input_tokens"],
                cachedContentTokenCount=u.get("input_tokens_details", {}).get("cached_tokens", 0),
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
