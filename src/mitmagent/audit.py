"""Check each outgoing request for content the profile removes, wherever it appears.

Rewrites edit the places a harness is known to put things. This check reads the sent request as a whole,
so content that arrives through a new channel, such as tools re-declared by a resumed session, is reported.
"""

import re

from mitmagent import t3
from mitmagent.alerts import Alert
from mitmagent.harnesses import RequestView

_T3_MARKERS_RE = re.compile(
    r"## T3 Code orchestration|<pull_request_linking>|<t3_code_(?:orchestration|instructions|tools)"
    r"|In case you're asked: you are running in T3 Code"
)
# A T3 tool named in a listing, such as Claude's deferred or newly available tools or Codex's namespaces.
_T3_LISTED_RE = re.compile(r"^[ \t]*(?:- )?(mcp__?t3[-_]code\w*)", re.M)


def findings(view: RequestView, profile, adapter) -> list[str]:
    found = [f"tool {name}" for name in view.tools if not adapter.tool_allowed(name, profile)]
    if profile.strip_t3:
        found += [f"tool {name}" for name in view.tools if t3.is_tool(name) and adapter.tool_allowed(name, profile)]
        found += sorted({f"listed {name}" for name in _T3_LISTED_RE.findall(view.system)})
        text = f"{view.system}\n{view.user_text}"
        found += sorted({f"text {marker}" for marker in _T3_MARKERS_RE.findall(text)})
    return found


def alert(found: list[str]) -> Alert:
    shown = ", ".join(found[:8]) + (f" and {len(found) - 8} more" if len(found) > 8 else "")
    return Alert(
        code="unremoved_content",
        title="Request kept content the profile removes",
        detail=f"Sent request contains {shown}. Inspect it with mitmagent diff.",
    )
