"""Claude Code builds its own Messages payload from native prompt and tool flags."""

from collections.abc import Iterable

from mitmagy.config import Profile
from mitmagy.harnesses import RequestView

CA_ENV = "NODE_EXTRA_CA_CERTS"
HOSTS = r"^api\.anthropic\.com(?::443)?$"
CORE_TOOLS = ("Bash", "Read", "Edit", "Write", "AskUserQuestion", "Skill", "ToolSearch")


def matches(path: str) -> bool:
    return path.partition("?")[0] == "/v1/messages"


def snapshot(body: dict) -> bool:
    return "tools" in body or len(body.get("system", [])) > 1


def select(flow, body: dict, profile, tracker) -> bool:
    return (
        isinstance(body.get("messages"), list)
        and any(
            isinstance(block, dict) and block.get("text", "").startswith("x-anthropic-billing-header:")
            for block in body.get("system", [])
        )
        and body.get("stream") is True
    )


def rewrite_request_with_warnings(body, profile, *, cwd):
    # Native launch flags let Claude serialize its own billing and cache metadata.
    return body, []


def launch(profile: Profile, args: list[str], env: dict, cwd: str) -> list[str]:
    flags = {arg.partition("=")[0] for arg in args}
    native = []
    if not profile.include_rules:
        env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] = "1"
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
        elif profile.drop_tools:
            native.append("--disallowedTools=" + ",".join(profile.drop_tools))
    if not profile.include_skills:
        native.append("--disable-slash-commands")
    if not profile.keep_mcp_tools or profile.strip_tools:
        native.append("--strict-mcp-config")
    return [*native, *args]


def usage(events: Iterable[dict]) -> tuple[dict | None, bool]:
    tokens = {}
    completed = False
    for event in events:
        if event.get("type") == "message_start":
            tokens.update(event["message"].get("usage", {}))
        elif event.get("type") == "message_delta":
            tokens.update(event.get("usage", {}))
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
    sys = body.get("system", [])
    system = [sys] if isinstance(sys, str) else [b.get("text", "") for b in sys]
    tools = {t["name"]: t for t in body.get("tools", []) if "name" in t}
    for m in body["messages"]:
        content = m.get("content", [])
        blocks = []
        for b in content if isinstance(content, list) else [{"text": content}]:
            t = b.get("tool", {}).get("definition", {})
            if b.get("type") == "tool_addition" and t.get("name"):
                tools[t["name"]] = t
            else:
                blocks.append(b)
                if m.get("role") == "user" and "text" in b:
                    user_text.append(b["text"])
        if blocks:
            messages.append({**m, "content": blocks})
    return RequestView("\n".join(filter(None, system)), tools, messages, "\n\n---\n\n".join(user_text))
