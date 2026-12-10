"""Remove what T3 Code adds to a harness's requests: its MCP tools, prompt sections and attachment metadata."""

import re

# T3's MCP server appears as `mcp__t3-code__*` (Claude, pi), `mcp__t3_code*` (Codex namespaces, pi aliases)
# and `mcp_t3-code_*` (agy).
_TOOL_RE = re.compile(r"mcp__?t3[-_]code")
_BLOCK_RE = re.compile(r"<(pull_request_linking|t3_code_orchestration(?:_\d+)?|t3_code_tools)>[\s\S]*?</\1>")
# ACP and pi prompts wrap the user's text after these blocks.
_PROMPT_BLOCK_RE = re.compile(
    r"<(t3_code_instructions|t3_code_orchestration_instructions)>([\s\S]*?)</\1>\s*"
    r"<user_request>\n([\s\S]*)\n</user_request>"
)
_PLAN_MODE_RE = re.compile(r"^## T3 Code interaction mode: Plan\n[\s\S]*?(?=\n## |\Z)", re.M)
_SECTION_RE = re.compile(
    r"^#{2,3} (?:T3 Code (?:orchestration|browser|devices)|Visuals and preview"
    r"|Background work you wait on|Text the user must read mid-turn)\n[\s\S]*?(?=^#|^<|\Z)",
    re.M,
)
_RUNTIME_WRAPPER_RE = re.compile(r"</?t3_code_runtime>")
_RUNTIME_PREAMBLE_RE = re.compile(r"(?<=<runtime_info>)In case you're asked: [^<\n]*?No need to mention this otherwise\. ")
_CONTEXT_RE = re.compile(r'<t3_context version="(\d+)">\n([\s\S]*?)\n?</t3_context>')
# The attachment's path follows the envelope; its MIME type, size and attachment ID add nothing.
_ATTACHMENT_ENTRY_RE = re.compile(r'<context kind="(?:image|file)" id="[^"]*">\n[\s\S]*?\n</context>\n?')


def is_tool(name: str) -> bool:
    return bool(_TOOL_RE.match(name))


def _prompt(match: re.Match) -> str:
    # Plan mode reaches ACP agents only through this block.
    plan = _PLAN_MODE_RE.search(match[2])
    return f"{plan[0].strip()}\n\n{match[3]}\n\n" if plan else f"{match[3]}\n\n"


def _context(match: re.Match) -> str:
    body = _ATTACHMENT_ENTRY_RE.sub("", match[2]).strip()
    return f'<t3_context version="{match[1]}">\n{body}\n</t3_context>' if body else ""


def strip_text(text: str) -> str:
    """Keep the user's text, project context and T3's file-link guidance; drop orchestration and tool guidance."""
    cleaned = _PROMPT_BLOCK_RE.sub(_prompt, text)
    cleaned = _BLOCK_RE.sub("", cleaned)
    cleaned = _SECTION_RE.sub("", cleaned)
    cleaned = _RUNTIME_WRAPPER_RE.sub("", cleaned)
    cleaned = _RUNTIME_PREAMBLE_RE.sub("", cleaned)
    cleaned = _CONTEXT_RE.sub(_context, cleaned)
    if cleaned == text:
        return text
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()
