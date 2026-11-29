"""Unified `mitmagy` CLI and mitmproxy session launcher."""

from __future__ import annotations

import argparse
import os
import sys
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path

from mitmagy import __version__
from mitmagy.capture import latest_run
from mitmagy.config import (
    Profile,
    dump_dir,
    list_profiles,
    load_profile,
    profiles_dir,
    scaffold_profile,
    validate_name,
)
from mitmagy.harnesses import HARNESSES
from mitmagy.inspect import format_stats, render_diff_html
from mitmagy.session import run_session

HELP_TEXT = f"""mitmagy {__version__} — Lean coding sessions for agy, Claude Code, and Codex

Usage:
  mitmagy [wrapper options] [agy|claude|codex] [native args...]
  mitmagy <command> [--harness agy|claude|codex] [args...]

Select a harness after wrapper options. Every argument after its name goes to the
native CLI. With no selector, mitmagy uses its original agy argument handling.
A symlink named agy, claude, or codex forwards every argument to that CLI.
MITMAGY_PROFILE selects the wrapper profile for any invocation.

Mode & profile options:
  -P, --profile NAME        Use a built-in or custom YAML profile (default: code)
  --bare                    Bare model mode: minimal prompt and tools, isolated workspace
  --web                     Isolated web search (agy and Claude)
  --passthrough             Forward native requests unmodified while capturing stats/diffs
  --show-config             Export profile overrides as reusable YAML

Prompt & tool overrides (composable with any profile):
  --system TEXT             Set inline system prompt
  --system-file PATH        Load system prompt template from file
  --append TEXT             Append text to the system prompt
  --tools LIST              Allowlist of built-in tools (comma-separated, repeatable)
  --add-tools LIST          Re-enable dropped tools (comma-separated, repeatable)
  --drop-tools LIST         Drop additional tools (comma-separated, repeatable)
  --no-tools                Remove all tools from the request
  --no-mcp                  Drop non-built-in (MCP/external) tools
  --no-skills               Omit all skills from the system prompt
  --no-builtin-skills       Omit agy's built-in skills (keep your own)
  --no-rules                Omit AGENTS.md / rule blocks
  --no-monitors             Short-circuit agy's LLM safety monitors and disable safety filtering
  --monitors                Keep agy's LLM safety monitors enabled
  --no-notify               Disable desktop notifications for misses/failures

Commands:
  stats [profile]           Show original vs rewritten sizes and API token usage
  diff [profile]            Render an HTML diff of prompt and tools (-o FILE, --open)
  profiles                  List built-in and custom YAML profiles
  init <name>               Create a starter YAML profile in ~/.config/mitmagy/profiles/
  path [profile]            Print the capture directory for a profile

General:
  -h, --help                Show this help (use `mitmagy -- --help` for agy's help)
  --version                 Print mitmagy version
"""


@dataclass
class RunOptions:
    harness: str = "agy"
    profile: str | None = None
    bare: bool = False
    web: bool = False
    passthrough: bool = False
    show_config: bool = False
    system: str | None = None
    system_file: str | None = None
    append: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    add_tools: list[str] = field(default_factory=list)
    drop_tools: list[str] = field(default_factory=list)
    no_tools: bool = False
    no_mcp: bool = False
    no_skills: bool = False
    no_builtin_skills: bool = False
    no_rules: bool = False
    skip_monitors: bool | None = None
    no_notify: bool = False


def _split_csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def parse_run_args(argv: list[str]) -> tuple[RunOptions, list[str]]:
    """Parse wrapper options up to the harness selector or native argument delimiter."""
    opts = RunOptions()
    native_args: list[str] = []
    it = iter(argv)

    def _take(flag: str, inline: str | None) -> str:
        if inline is not None:
            return inline
        try:
            return next(it)
        except StopIteration:
            raise SystemExit(f"mitmagy: {flag} requires a value")

    for arg in it:
        if not native_args and arg in HARNESSES:
            opts.harness = arg
            native_args.extend(it)
            break
        if arg == "--":
            native_args.extend(it)
            break

        flag, sep, inline = arg.partition("=")
        val = inline if sep else None

        if flag in ("-P", "--profile"):
            opts.profile = _take(flag, val)
        elif flag == "--bare" and not sep:
            opts.bare = True
        elif flag == "--web" and not sep:
            opts.web = True
        elif flag == "--passthrough" and not sep:
            opts.passthrough = True
        elif flag == "--show-config" and not sep:
            opts.show_config = True
        elif flag == "--system":
            opts.system = _take(flag, val)
        elif flag == "--system-file":
            opts.system_file = _take(flag, val)
        elif flag == "--append":
            opts.append.append(_take(flag, val))
        elif flag == "--tools":
            opts.tools.extend(_split_csv(_take(flag, val)))
        elif flag == "--add-tools":
            opts.add_tools.extend(_split_csv(_take(flag, val)))
        elif flag == "--drop-tools":
            opts.drop_tools.extend(_split_csv(_take(flag, val)))
        elif flag == "--no-tools" and not sep:
            opts.no_tools = True
        elif flag == "--no-mcp" and not sep:
            opts.no_mcp = True
        elif flag == "--no-skills" and not sep:
            opts.no_skills = True
        elif flag == "--no-builtin-skills" and not sep:
            opts.no_builtin_skills = True
        elif flag == "--no-rules" and not sep:
            opts.no_rules = True
        elif flag == "--no-monitors" and not sep:
            opts.skip_monitors = True
        elif flag == "--monitors" and not sep:
            opts.skip_monitors = False
        elif flag == "--no-notify" and not sep:
            opts.no_notify = True
        else:
            native_args.append(arg)

    return opts, native_args


def resolve_profile(opts: RunOptions, *, user_profiles_dir: Path | None = None) -> Profile:
    """Resolve base profile from CLI flags and apply any inline overrides."""
    chosen = [
        name
        for name, active in (("bare", opts.bare), ("web", opts.web), ("passthrough", opts.passthrough))
        if active
    ]
    if opts.profile is not None:
        chosen.append(opts.profile)
    if len(chosen) > 1:
        raise SystemExit(f"mitmagy: choose only one mode/profile, got: {', '.join(chosen)}")

    profile_name = chosen[0] if chosen else os.environ.get("MITMAGY_PROFILE") or "code"
    try:
        profile = load_profile(profile_name, user_profiles_dir=user_profiles_dir, harness=opts.harness)
    except (KeyError, ValueError) as exc:
        raise SystemExit(f"mitmagy: {exc}")

    if opts.harness != "agy" and (opts.no_builtin_skills or opts.skip_monitors is not None):
        raise SystemExit("mitmagy: --no-builtin-skills and monitor options apply to agy")
    if opts.system is not None and opts.system_file is not None:
        raise SystemExit("mitmagy: pass either --system or --system-file, not both")

    if opts.system is not None:
        profile.system_prompt = opts.system
        profile.system_file = None
        if profile.system_mode == "passthrough":
            profile.system_mode = "replace"
    elif opts.system_file is not None:
        resolved = Path(opts.system_file).expanduser().resolve()
        if not resolved.is_file():
            raise SystemExit(f"mitmagy: system prompt file not found: {resolved}")
        profile.system_file = str(resolved)
        profile.system_prompt = None
        if profile.system_mode == "passthrough":
            profile.system_mode = "replace"

    if opts.append:
        extra = "\n\n".join(opts.append)
        profile.system_append = f"{profile.system_append}\n\n{extra}" if profile.system_append else extra

    if opts.no_tools:
        profile.strip_tools = True
    if opts.tools:
        profile.strip_tools = False
        profile.keep_tools = list(dict.fromkeys(opts.tools))
        profile.drop_tools = [t for t in profile.drop_tools if t not in opts.tools]
    if opts.add_tools:
        profile.strip_tools = False
        profile.drop_tools = [t for t in profile.drop_tools if t not in opts.add_tools]
        if profile.keep_tools is not None:
            profile.keep_tools = list(dict.fromkeys([*profile.keep_tools, *opts.add_tools]))
    if opts.drop_tools:
        profile.drop_tools = list(dict.fromkeys([*profile.drop_tools, *opts.drop_tools]))

    if opts.no_mcp:
        profile.keep_mcp_tools = False
    if opts.no_skills:
        profile.include_skills = False
    if opts.no_builtin_skills:
        profile.drop_builtin_skills = True
    if opts.no_rules:
        profile.include_rules = False
    if opts.skip_monitors is not None:
        profile.skip_monitors = opts.skip_monitors
    if opts.no_notify:
        profile.notify = False

    if profile.system_file is not None and not Path(profile.system_file).expanduser().is_file():
        raise SystemExit(f"mitmagy: system prompt file not found: {profile.system_file}")

    return profile


def _inspection_args(parser: argparse.ArgumentParser, argv: list[str]):
    parser.add_argument("profile", type=validate_name, nargs="?", default="code")
    parser.add_argument("--harness", choices=HARNESSES, default="agy")
    parser.add_argument(
        "--against", type=validate_name, metavar="PROFILE", help="Compare with a captured baseline"
    )
    args = parser.parse_args(argv)
    directory = latest_run(dump_dir(args.profile, args.harness))
    baseline = latest_run(dump_dir(args.against, args.harness)) if args.against else None
    return args, directory, baseline


def _cmd_stats(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="mitmagy stats", description="Show original vs rewritten request sizes and token usage"
    )
    args, directory, baseline = _inspection_args(parser, argv)
    try:
        print(format_stats(args.profile, base_dump=directory, baseline=baseline))
    except FileNotFoundError as exc:
        print(f"mitmagy: {exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_diff(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="mitmagy diff", description="Render an HTML diff of the last original vs sent request"
    )
    parser.add_argument("-o", "--output", help="Output HTML path (default: cache dir diff.html)")
    parser.add_argument("--open", action="store_true", help="Open the HTML diff in the default browser")
    args, directory, baseline = _inspection_args(parser, argv)
    try:
        html_doc = render_diff_html(args.profile, base_dump=directory, baseline=baseline)
    except FileNotFoundError as exc:
        print(f"mitmagy: {exc}", file=sys.stderr)
        return 1
    out = Path(args.output) if args.output else directory / "diff.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html_doc)
    print(out)
    if args.open:
        webbrowser.open(out.resolve().as_uri())
    return 0


def _cmd_profiles(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="mitmagy profiles")
    parser.add_argument("--harness", choices=HARNESSES, default="agy")
    args = parser.parse_args(argv)
    for profile, source in list_profiles(harness=args.harness):
        print(f"{profile.name:<14} [{source:<8}]  {profile.description}")
    print(f"\nCustom profiles directory: {profiles_dir(args.harness)}")
    return 0


def _cmd_init(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="mitmagy init", description="Create a starter custom YAML profile")
    parser.add_argument("name", help="Name for the new profile (writes <name>.yaml)")
    parser.add_argument("--extends", default="code", help="Base profile to inherit from (default: code)")
    parser.add_argument("--harness", choices=HARNESSES, default="agy")
    args = parser.parse_args(argv)
    try:
        path = scaffold_profile(args.name, extends=args.extends, harness=args.harness)
    except (KeyError, FileExistsError, ValueError) as exc:
        print(f"mitmagy: {exc}", file=sys.stderr)
        return 1
    print(f"Created {path}")
    return 0


def _cmd_path(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="mitmagy path", description="Print the capture directory for a profile"
    )
    parser.add_argument(
        "profile", type=validate_name, nargs="?", default="code", help="Profile name (default: code)"
    )
    parser.add_argument("--harness", choices=HARNESSES, default="agy")
    args = parser.parse_args(argv)
    print(latest_run(dump_dir(args.profile, args.harness)))
    return 0


_SUBCOMMANDS = {
    "stats": _cmd_stats,
    "diff": _cmd_diff,
    "profiles": _cmd_profiles,
    "init": _cmd_init,
    "path": _cmd_path,
}


def main(argv: list[str] | None = None) -> None:
    """Entry point for `mitmagy`."""
    raw = list(sys.argv[1:] if argv is None else argv)

    invoked = Path(sys.argv[0]).name
    if invoked in HARNESSES:
        sys.exit(run_session(resolve_profile(RunOptions(harness=invoked)), raw, invoked))
    if raw and raw[0] in ("-h", "--help"):
        print(HELP_TEXT, end="")
        sys.exit(0)
    if raw and raw[0] == "--version":
        print(f"mitmagy {__version__}")
        sys.exit(0)
    if raw and raw[0] in _SUBCOMMANDS:
        sys.exit(_SUBCOMMANDS[raw[0]](raw[1:]))

    opts, native_args = parse_run_args(raw)
    profile = resolve_profile(opts)
    if opts.show_config:
        base = load_profile(profile.name, harness=opts.harness)
        print(profile.to_yaml(base=base), end="")
        sys.exit(0)
    sys.exit(run_session(profile, native_args, opts.harness))
