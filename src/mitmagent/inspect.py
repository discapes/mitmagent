"""Terminal stats and HTML diff viewer for captured mitmagent requests."""

from __future__ import annotations

import difflib
import html
import json
import re
import time
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from string import Template
from typing import Any

from mitmagent import audit
from mitmagent.alerts import format_warning_lines
from mitmagent.capture import last_activity, run_info
from mitmagent.config import load_profile
from mitmagent.harnesses import RequestView, agy, claude, codex, protocol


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
        len(json.dumps(body, ensure_ascii=False)),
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
    base_dump: Path,
    baseline: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]:
    d = base_dump
    orig_path = baseline / "request.json" if baseline else d / "original_request.json"
    sent_path = d / "request.json"
    if baseline and not orig_path.is_file():
        raise FileNotFoundError(f"No baseline request at {orig_path}")
    if not orig_path.is_file() or not sent_path.is_file():
        raise FileNotFoundError(
            f"No captured request in {d}. Run a session with the selected harness and profile first."
        )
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


def load_warnings(profile: str, *, base_dump: Path) -> list[dict[str, Any]]:
    d = base_dump
    path = d / "warnings.json"
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text())
    except ValueError:
        return []
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def format_stats(profile: str, *, base_dump: Path, baseline: Path | None = None) -> str:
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


def _compact_count(value: int) -> str:
    magnitude = abs(value)
    if magnitude >= 1_000_000:
        return f"{value / 1_000_000:.1f}".rstrip("0").rstrip(".") + "M"
    if magnitude >= 1_000:
        return f"{value / 1_000:.1f}".rstrip("0").rstrip(".") + "k"
    return f"{value:,}"


def _headline_pct(before: int, after: int) -> str:
    delta = (after - before) / before * 100
    if delta == 0:
        return "0%"
    if abs(delta) < 10:
        return f"{delta:+.1f}%"
    return f"{round(delta):+d}%"


def _block(text: str, kind: str) -> str:
    return f'<pre class="diff {kind}"><span>{html.escape(text)}</span></pre>'


def _diff_html(old: str, new: str) -> str:
    if not old and not new:
        return ""
    left, right = old.splitlines(keepends=True), new.splitlines(keepends=True)
    out = []
    for op, a, b, c, d in difflib.SequenceMatcher(None, left, right).get_opcodes():
        if op == "equal":
            out.append(_block("".join(left[a:b]), "equal"))
        if op in ("replace", "delete"):
            out.append(_block("".join(left[a:b]), "remove"))
        if op in ("replace", "insert"):
            out.append(_block("".join(right[c:d]), "add"))
    return "".join(out)


_REPORT_ID = re.compile(
    r"(?<![0-9a-f])[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?![0-9a-f])"
    r"|(?<=; cch=)[0-9a-f]{5}(?=;)",
    re.I,
)


def _fixed_id(match: re.Match[str]) -> str:
    source = match[0]
    if len(source) == 5:
        return "5b4c2"
    return "dbf6c038-4ae2-415d-8c53-861a57ed235b"


def _report_payload(payload: dict) -> dict:
    text = json.dumps(payload, ensure_ascii=False)
    # Claude can inject the signed-in account as prose. Leave ordinary email addresses alone.
    for email in set(re.findall(r"The user's email address is ([^\s\"<>]+@[^\s\"<>]+)\. ", text)):
        text = text.replace(email, "developer@example.org")
    return json.loads(_REPORT_ID.sub(_fixed_id, text))


def _metric_card(label: str, before: int, after: int) -> str:
    delta = _pct_delta(before, after)
    cls = "good" if after < before else "bad" if after > before else ""
    delta_cls = f"metric-delta {cls}".strip()
    return (
        f'<div class="metric">'
        f'<span class="metric-label">{label}</span>'
        f'<div class="metric-row">'
        f'<span class="metric-value">{before:,} &rarr; {after:,}</span>'
        f'<span class="{delta_cls}">{delta}</span>'
        f"</div></div>"
    )


def _tool_chars(tool: dict[str, Any] | None) -> int:
    return len(json.dumps(tool, ensure_ascii=False)) if tool else 0


def render_diff_html(profile: str, *, base_dump: Path, baseline: Path | None = None) -> str:
    original, sent, usage, _ = load_captured(profile, base_dump=base_dump, baseline=baseline)
    original, sent = _report_payload(original), _report_payload(sent)
    before, after = measure_payload(original), measure_payload(sent)
    old, new = _view(original), _view(sent)
    harness = "Antigravity" if "request" in sent else "Claude Code" if "messages" in sent else "Codex CLI"

    baseline_usage = baseline / "usage.json" if baseline else None
    before_tokens: int | None = None
    after_tokens: int | None = None
    if usage and baseline_usage and baseline_usage.is_file():
        previous = json.loads(baseline_usage.read_text())
        before_tokens = int(previous.get("promptTokenCount", 0))
        after_tokens = int(usage.get("promptTokenCount", 0))

    if before_tokens and after_tokens is not None:
        pct = _headline_pct(before_tokens, after_tokens)
        headline = f"{harness}: {_compact_count(before_tokens)} &rarr; {_compact_count(after_tokens)} tokens"
        title = f"{harness}: {_compact_count(before_tokens)} → {_compact_count(after_tokens)} tokens ({pct}) | mitmagent"
        badge_cls = "savings increase" if after_tokens > before_tokens else "savings"
        savings_badge = f'<span class="{badge_cls}">{pct}</span>'
        saved = before_tokens - after_tokens
        if saved > 0:
            monthly = saved * 30 * 30
            subtitle = f"Saves {_compact_count(monthly)} tokens a month at 30 conversations a day"
        elif saved == 0:
            subtitle = "No token change"
        else:
            subtitle = f"Uses {_compact_count(-saved)} more tokens per request"
        primary_metric = ("Input tokens", before_tokens, after_tokens)
    elif before.total_chars > 0:
        pct = _headline_pct(before.total_chars, after.total_chars)
        headline = f"{harness}: {_compact_count(before.total_chars)} &rarr; {_compact_count(after.total_chars)} chars"
        title = f"{harness}: {_compact_count(before.total_chars)} → {_compact_count(after.total_chars)} chars ({pct}) | mitmagent"
        badge_cls = "savings increase" if after.total_chars > before.total_chars else "savings"
        savings_badge = f'<span class="{badge_cls}">{pct}</span>'
        saved_chars = before.total_chars - after.total_chars
        if saved_chars > 0:
            subtitle = f"Saves {_compact_count(saved_chars)} characters per request"
        elif saved_chars == 0:
            subtitle = "No change between baseline and sent request"
        else:
            subtitle = f"Adds {_compact_count(-saved_chars)} characters per request"
        primary_metric = ("Request characters", before.total_chars, after.total_chars)
    else:
        headline = harness
        title = f"{harness} | mitmagent"
        savings_badge = ""
        subtitle = ""
        primary_metric = ("Request characters", before.total_chars, after.total_chars)

    metrics = "".join(
        _metric_card(label, a, b)
        for label, a, b in [
            primary_metric,
            ("System characters", before.system_chars, after.system_chars),
            ("Tool schema characters", before.tools_chars, after.tools_chars),
            ("Tools", before.tool_count, after.tool_count),
        ]
    )

    groups: dict[str, list[str]] = {"Changed": [], "Added": [], "Unchanged": [], "Removed": []}
    for name in sorted(old.tools.keys() | new.tools.keys()):
        left, right = old.tools.get(name), new.tools.get(name)
        left_chars, right_chars = _tool_chars(left), _tool_chars(right)
        if left is None:
            status = "Added"
            size_label = f"+{_compact_count(right_chars)}"
        elif right is None:
            status = "Removed"
            size_label = f"&minus;{_compact_count(left_chars)}"
        elif left == right:
            status = "Unchanged"
            size_label = _compact_count(right_chars)
        else:
            status = "Changed"
            size_label = f"{_compact_count(left_chars)} &rarr; {_compact_count(right_chars)}"

        descriptions = [tool.get("description", "") if tool else "" for tool in (left, right)]
        schemas = [
            json.dumps(
                {k: v for k, v in tool.items() if k != "description"},
                indent=2,
                ensure_ascii=False,
                sort_keys=True,
            )
            if tool
            else ""
            for tool in (left, right)
        ]
        sections: list[str] = []
        desc_diff = _diff_html(*descriptions)
        if desc_diff:
            sections.append(f'<div class="tool-section"><div class="section-label">Description</div>{desc_diff}</div>')
        schema_diff = _diff_html(*schemas)
        if schema_diff:
            sections.append(f'<div class="tool-section"><div class="section-label">Parameters</div>{schema_diff}</div>')

        groups[status].append(
            f'<details class="tool tool-{status.lower()}">'
            f'<summary><span class="dot"></span>'
            f'<span class="toolname">{html.escape(name)}</span>'
            f'<span class="tool-size">{size_label}</span></summary>'
            f'<div class="tool-body">{"".join(sections)}</div>'
            f"</details>"
        )

    tool_groups_html = "".join(
        f'<section class="tool-group">'
        f'<h3 class="group-title"><span>{status}</span><span class="group-count">{len(entries)}</span></h3>'
        f'{"".join(entries)}'
        f"</section>"
        for status, entries in groups.items()
        if entries
    )

    kept_count = len(groups["Changed"]) + len(groups["Added"]) + len(groups["Unchanged"])
    removed_count = len(groups["Removed"])
    if kept_count or removed_count:
        parts = [f"{kept_count} kept"]
        if removed_count:
            parts.append(f"{removed_count} removed")
        tools_meta = ", ".join(parts)
    else:
        tools_meta = "0 tools"

    system_meta = (
        "Unchanged"
        if old.system == new.system
        else f"{before.system_chars:,} &rarr; {after.system_chars:,} chars ({_pct_delta(before.system_chars, after.system_chars)})"
    )
    system_html = _diff_html(old.system, new.system) or '<p class="empty">No system prompt.</p>'

    messages = ""
    if old.user_text or new.user_text:
        msg_meta = (
            "Unchanged"
            if old.user_text == new.user_text
            else f"{len(old.user_text):,} &rarr; {len(new.user_text):,} chars ({_pct_delta(len(old.user_text), len(new.user_text))})"
        )
        messages = (
            f'<section class="card">'
            f'<div class="card-head"><h2>User messages</h2><span class="meta">{msg_meta}</span></div>'
            f'<div class="diff-body">{_diff_html(old.user_text, new.user_text)}</div>'
            f"</section>"
        )

    subtitle_html = f'<p class="subtitle">{html.escape(subtitle)}</p>' if subtitle else ""
    return Template(Path(__file__).with_name("report.html").read_text()).substitute(
        title=html.escape(title),
        headline=headline,
        savings_badge=savings_badge,
        subtitle_html=subtitle_html,
        metrics=metrics,
        system_meta=system_meta,
        system=system_html,
        tools_meta=tools_meta,
        tools=tool_groups_html or '<p class="empty">No tools declared.</p>',
        messages=messages,
    )


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records = []
    for line in path.read_text().splitlines():
        try:
            records.append(json.loads(line))
        except ValueError:
            continue
    return records


def _sent_findings(run: Path, harness: str, info: dict[str, Any]) -> list[str]:
    """Check the run's last sent request against its profile and launch options."""
    sent = run / "request.json"
    if not sent.is_file():
        return []
    adapter = protocol(harness)
    try:
        profile = load_profile(info.get("profile") or run.parent.name, harness=harness)
    except (SystemExit, ValueError, FileNotFoundError):
        return []
    args = info.get("args")
    launched_with = getattr(adapter, "launched_with", lambda _: nullcontext())
    with launched_with(args if args is not None else adapter.launch(profile, [], {}, "/")):
        return audit.findings(adapter.view(json.loads(sent.read_text())), profile, adapter)


def summarize_runs(cache: Path, harnesses: tuple[str, ...], days: float) -> str:
    """One row per run active in the last `days`: what it sent, what it cost, and what went wrong."""
    home = str(Path.home())
    cutoff = time.time() - days * 86400
    lines: list[str] = []
    for harness in harnesses:
        rows: list[tuple[str, ...]] = []
        idle = 0
        runs = [run for run in (cache / harness).glob("*/run-*") if run.is_dir() and last_activity(run) >= cutoff]
        for run in sorted(runs, key=last_activity):
            info = run_info(run)
            turns = _read_jsonl(run / "turns.jsonl")
            requests = [t for t in turns if "tools" in t]
            usages = [t["usage"] for t in turns if "usage" in t]
            if not requests and (run / "request.json").is_file():
                view = _view(json.loads((run / "request.json").read_text()))
                overhead = len(view.system) + len(json.dumps(list(view.tools.values()), ensure_ascii=False))
                requests = [{"tools": len(view.tools), "overhead_chars": overhead}]
            if not usages and (run / "usage.json").is_file():
                usages = [json.loads((run / "usage.json").read_text())]
            issues = [f"{w['code']}×{w.get('count', 1)}" for w in load_warnings("", base_dump=run)]
            if not requests and not usages and not issues:
                # Probes such as `--version` or `mcp list` start a run without calling the model.
                idle += 1
                continue
            if found := _sent_findings(run, harness, info):
                issues.append(f"sent {len(found)} removable: {', '.join(found[:3])}")
            session = json.loads((run / "session.json").read_text()) if (run / "session.json").is_file() else {}

            def most(key: str, records: list[dict[str, Any]]) -> str:
                values = [int(record.get(key, 0)) for record in records]
                return f"{max(values):,d}" if values else "-"

            rows.append((
                time.strftime("%m-%d %H:%M", time.localtime(last_activity(run))),
                str(info.get("profile") or run.parent.name),
                str(session.get("turns", len(usages))),
                most("tools", requests),
                most("overhead_chars", requests),
                most("promptTokenCount", usages),
                str(info.get("cwd", "")).replace(home, "~", 1) or "-",
                "; ".join(issues) or "-",
            ))
        if not rows and not idle:
            continue
        lines.append(f"{harness}: {len(rows)} runs in the last {days:g} days" + (f", {idle} without model requests" if idle else ""))
        header = ("Last active", "Profile", "Turns", "Tools", "Overhead", "Max input", "Folder", "Issues")
        widths = [max(len(row[i]) for row in (header, *rows)) for i in range(len(header) - 1)]
        right = {2, 3, 4, 5}
        for row in (header, *rows):
            cells = [cell.rjust(widths[i]) if i in right else cell.ljust(widths[i]) for i, cell in enumerate(row[:-1])]
            lines.append("  " + "  ".join([*cells, row[-1]]))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n" if lines else f"No runs in the last {days:g} days.\n"
