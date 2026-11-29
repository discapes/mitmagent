"""Terminal stats and HTML diff viewer for captured mitmagy requests."""

from __future__ import annotations

import difflib
import html
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mitmagy.alerts import format_warning_lines
from mitmagy.capture import latest_run
from mitmagy.config import dump_dir
from mitmagy.harnesses import RequestView, agy, claude, codex

_TOKEN_RE = re.compile(r"\n|[^\n]+?(?:(?<=[.!?])(?= )|(?=\n)|$)")


@dataclass
class PayloadStats:
    total_chars: int
    system_chars: int
    tools_chars: int
    tool_count: int
    tool_names: list[str]
    contents_chars: int
    model: str


def _view(body: dict) -> RequestView:
    if "request" in body:
        return agy.view(body)
    if "messages" in body:
        return claude.view(body)
    return codex.view(body)


def measure_payload(body: dict[str, Any]) -> PayloadStats:
    view = _view(body)
    return PayloadStats(
        len(json.dumps(body.get("request", body), ensure_ascii=False)),
        len(view.system),
        len(json.dumps(list(view.tools.values()), ensure_ascii=False)) if view.tools else 0,
        len(view.tools),
        list(view.tools),
        len(json.dumps(view.messages, ensure_ascii=False)),
        str(body.get("model", "")),
    )


def _pct_delta(before: int, after: int) -> str:
    if before == 0:
        return "—"
    delta = (after - before) / before * 100
    if delta == 0:
        return "0.0%"
    return f"{delta:+.1f}%"


def load_captured(
    profile: str,
    *,
    base_dump: Path | None = None,
    baseline: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]:
    d = base_dump if base_dump is not None else latest_run(dump_dir(profile))
    orig_path = baseline / "request.json" if baseline else d / "original_request.json"
    sent_path = d / "request.json"
    if baseline and not orig_path.is_file():
        raise FileNotFoundError(f"No baseline request at {orig_path}")
    if not orig_path.is_file() or not sent_path.is_file():
        hint = (
            "mitmagy"
            if profile == "code"
            else (
                f"mitmagy --{profile}" if profile in ("bare", "passthrough") else f"mitmagy --profile {profile}"
            )
        )
        raise FileNotFoundError(f"No captured requests in {d}. Run `{hint}` first.")
    original = json.loads(orig_path.read_text())
    sent = json.loads(sent_path.read_text())
    usage_path = d / "usage.json"
    session_path = d / "session.json"
    usage = json.loads(usage_path.read_text()) if usage_path.is_file() else None
    session = json.loads(session_path.read_text()) if session_path.is_file() else None
    return original, sent, usage, session


def _format_usage_line(label: str, data: dict[str, Any]) -> str:
    prompt_tok = int(data.get("promptTokenCount", 0))
    cached_tok = int(data.get("cachedContentTokenCount", 0))
    cand_tok = int(data.get("candidatesTokenCount", 0))
    thought_tok = int(data.get("thoughtsTokenCount", 0))
    if cached_tok and prompt_tok:
        cache_str = f" ({cached_tok:,d} cached, {cached_tok / prompt_tok * 100:.0f}%)"
    elif cached_tok:
        cache_str = f" ({cached_tok:,d} cached)"
    else:
        cache_str = ""
    thought_str = f"  |  Thoughts: {thought_tok:,d}" if thought_tok else ""
    return f"{label}: Prompt {prompt_tok:,d}{cache_str}  |  Output: {cand_tok:,d}{thought_str}"


def load_warnings(profile: str, *, base_dump: Path | None = None) -> list[dict[str, Any]]:
    d = base_dump if base_dump is not None else latest_run(dump_dir(profile))
    path = d / "warnings.json"
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text())
    except ValueError:
        return []
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def format_stats(profile: str, *, base_dump: Path | None = None, baseline: Path | None = None) -> str:
    original, sent, usage, session = load_captured(profile, base_dump=base_dump, baseline=baseline)
    warnings = load_warnings(profile, base_dump=base_dump)
    before = measure_payload(original)
    after = measure_payload(sent)
    dropped = [t for t in before.tool_names if t not in after.tool_names]

    lines = [
        f"Profile: {profile}  |  Model: {after.model or 'unknown'}",
        "",
        f"{'Component':<18} {'Original':>10} {'Sent':>10} {'Change':>9}",
        f"{'-' * 18} {'-' * 10} {'-' * 10} {'-' * 9}",
        f"{'System prompt':<18} {before.system_chars:>10,d} {after.system_chars:>10,d} {_pct_delta(before.system_chars, after.system_chars):>9}",
        f"{'Tools (chars)':<18} {before.tools_chars:>10,d} {after.tools_chars:>10,d} {_pct_delta(before.tools_chars, after.tools_chars):>9}",
        f"{'Tools (count)':<18} {before.tool_count:>10d} {after.tool_count:>10d} {_pct_delta(before.tool_count, after.tool_count):>9}",
        f"{'Messages':<18} {before.contents_chars:>10,d} {after.contents_chars:>10,d} {_pct_delta(before.contents_chars, after.contents_chars):>9}",
        f"{'Total request':<18} {before.total_chars:>10,d} {after.total_chars:>10,d} {_pct_delta(before.total_chars, after.total_chars):>9}",
    ]
    if "messages" in sent and baseline is None:
        lines = [
            lines[0],
            "",
            f"System prompt: {after.system_chars:,d} chars",
            f"Tools: {after.tools_chars:,d} chars",
            f"Messages: {after.contents_chars:,d} chars",
            f"Total request: {after.total_chars:,d} chars",
            "Claude builds the lean request natively. Use --against passthrough to compare captures.",
        ]
    if after.tool_names:
        lines.append(f"\nKept tools ({len(after.tool_names)}): {', '.join(after.tool_names)}")
    if dropped:
        lines.append(f"Dropped tools ({len(dropped)}): {', '.join(dropped)}")
    if usage:
        lines.append("")
        lines.append(_format_usage_line("Last turn", usage))
    if session and int(session.get("turns", 0)) > 1:
        lines.append(_format_usage_line(f"Session ({session['turns']} turns)", session))
    if warnings:
        lines.append("")
        lines.append(f"Warnings ({len(warnings)}):")
        lines.extend(f"  {line}" for line in format_warning_lines(warnings))
    return "\n".join(lines)


def _span(tokens: list[str], cls: str | None) -> str:
    text = html.escape("".join(tokens))
    return f'<span class="{cls}">{text}</span>' if cls and text.strip() else text


def _diff_html(old: str, new: str) -> str:
    a, b = _TOKEN_RE.findall(old), _TOKEN_RE.findall(new)
    out = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        out.append(_span(a[i1:i2], None) if op == "equal" else _span(a[i1:i2], "r") + _span(b[j1:j2], "a"))
    return "".join(out)


def render_diff_html(profile: str, *, base_dump: Path | None = None, baseline: Path | None = None) -> str:
    original, sent, usage, _session = load_captured(profile, base_dump=base_dump, baseline=baseline)
    before = measure_payload(original)
    after = measure_payload(sent)
    old, new = _view(original), _view(sent)
    old_tools, new_tools = (
        {k: json.dumps(v, indent=2, ensure_ascii=False) for k, v in view.tools.items()} for view in (old, new)
    )
    status_order = {"trimmed": 0, "added": 1, "unchanged": 2, "dropped": 3}
    tool_entries = []
    for name in old_tools | new_tools:
        status = (
            "dropped"
            if name not in new_tools
            else (
                "added"
                if name not in old_tools
                else ("trimmed" if old_tools[name] != new_tools[name] else "unchanged")
            )
        )
        tool_entries.append((status_order[status], name, status))
    tool_entries.sort(key=lambda item: item[0])

    tool_sections = [
        f'<details class="tool" {"open" if status in ("trimmed", "added") else ""}>'
        f'<summary>{html.escape(name)} <span class="badge {status}">{status}</span></summary>'
        f"<pre>{_diff_html(old_tools.get(name, ''), new_tools.get(name, ''))}</pre>"
        f"</details>"
        for _, name, status in tool_entries
    ]

    old_msgs, new_msgs = old.user_text, new.user_text
    messages_section = (
        f"<h2>User messages</h2>\n<pre>{_diff_html(old_msgs, new_msgs)}</pre>" if old_msgs != new_msgs else ""
    )

    usage_cell = (
        f"<div><span>Prompt tokens</span><strong>{usage.get('promptTokenCount', 0):,d}</strong></div>"
        if usage
        else ""
    )

    comparison = (
        "Claude builds the lean request natively. Use --against passthrough to compare captures."
        if "messages" in sent and baseline is None
        else "Captured request comparison."
    )
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>mitmagy diff ({html.escape(profile)})</title>
<style>
:root {{ --bg: #fbfbfa; --fg: #1d1c1a; --muted: #6b6862; --border: #e5e3dc; --a: #dcf2e3; --af: #134d2c; --r: #fbe0dd; --rf: #7d1d14; }}
@media (prefers-color-scheme: dark) {{
  :root {{ --bg: #161615; --fg: #e9e8e4; --muted: #a09d96; --border: #2c2b28; --a: #173a24; --af: #b9ecc9; --r: #4a1d19; --rf: #ffc9c2; }}
}}
body {{ margin: 0; background: var(--bg); color: var(--fg); font: 15px/1.55 ui-sans-serif, system-ui, sans-serif; }}
main {{ max-width: 980px; margin: 0 auto; padding: 48px 20px 96px; }}
h1 {{ font-size: 26px; margin: 0 0 8px; }}
h2 {{ font-size: 19px; margin: 44px 0 12px; }}
p {{ color: var(--muted); margin: 0; }}
.summary {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; margin: 24px 0 0; }}
.summary div {{ border: 1px solid var(--border); border-radius: 8px; padding: 12px 14px; }}
.summary span {{ display: block; color: var(--muted); font-size: 13px; }}
.summary strong {{ display: block; font-size: 17px; margin-top: 2px; font-weight: 600; }}
pre {{ font: 13px/1.65 ui-monospace, "SF Mono", Menlo, monospace; white-space: pre-wrap; overflow-wrap: anywhere; margin: 10px 0 0; }}
details.tool {{ border-top: 1px solid var(--border); padding: 10px 0; }}
details.tool summary {{ cursor: pointer; font: 14px/1.4 ui-monospace, "SF Mono", Menlo, monospace; }}
.badge {{ font: 12px/1 ui-sans-serif, system-ui, sans-serif; padding: 2px 7px; border-radius: 99px; margin-left: 6px; }}
.badge.dropped {{ background: var(--r); color: var(--rf); }}
.badge.trimmed, .badge.added {{ background: var(--a); color: var(--af); }}
.badge.unchanged {{ border: 1px solid var(--border); color: var(--muted); }}
.a {{ background: var(--a); color: var(--af); }}
.r {{ background: var(--r); color: var(--rf); }}
.a, .r {{ border-radius: 3px; box-decoration-break: clone; -webkit-box-decoration-break: clone; }}
</style></head><body><main>
<h1>mitmagy: {html.escape(profile)}</h1>
<p>{comparison} <span class="a">added</span>, <span class="r">removed</span>.</p>
<div class="summary">
  <div><span>Total request</span><strong>{before.total_chars:,d} &rarr; {after.total_chars:,d} ({_pct_delta(before.total_chars, after.total_chars)})</strong></div>
  <div><span>System prompt</span><strong>{before.system_chars:,d} &rarr; {after.system_chars:,d} ({_pct_delta(before.system_chars, after.system_chars)})</strong></div>
  <div><span>Tools</span><strong>{before.tool_count} &rarr; {after.tool_count} ({before.tools_chars:,d} &rarr; {after.tools_chars:,d})</strong></div>
  {usage_cell}
</div>
<h2>System prompt</h2>
<pre>{_diff_html(old.system, new.system)}</pre>
<h2>Tools</h2>
{"".join(tool_sections) if tool_sections else "<p>No tools in request.</p>"}
{messages_section}
</main></body></html>"""
