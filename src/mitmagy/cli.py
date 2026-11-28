"""Unified `mitmagy` CLI and mitmproxy session launcher."""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import time
import webbrowser
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

import certifi

from mitmagy import __version__
from mitmagy.alerts import Alert, atomic_write_json, format_warning_lines, send_notification
from mitmagy.config import (
    BUILTIN_PROFILES,
    MODEL_HOST,
    PACKAGE_DIR,
    Profile,
    cache_dir,
    data_dir,
    dump_dir,
    list_profiles,
    load_profile,
    profiles_dir,
    scaffold_profile,
)
from mitmagy.inspect import format_stats, render_diff_html

MITMDUMP = Path(sys.executable).parent / "mitmdump"
STARTUP_TIMEOUT_S = 15.0
ADDON_READY_GRACE_S = 3.0

HELP_TEXT = f"""mitmagy {__version__} — Antigravity CLI (agy) with a lean prompt, trimmed tools, and YAML profiles

Usage:
  mitmagy [mitmagy options] [agy args...]
  mitmagy <command> [args...]

By default, `mitmagy` runs the `code` profile in the current directory and forwards
all unrecognized flags directly to `agy` (-c, -p, --model, --mode, --effort, etc.).
Use `--` to forward flags like `--help` directly to `agy`.

Mode & profile options:
  -P, --profile NAME        Use a built-in or custom YAML profile (default: code)
  --bare                    Bare model mode: zero prompt, zero tools, isolated session
  --web                     Bare model mode with web search (search_web tool only, isolated session)
  --passthrough             Forward agy requests unmodified while capturing stats/diffs
  --show-config             Print the resolved profile as YAML and exit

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
    """Split mitmagy options from pass-through agy arguments."""
    opts = RunOptions()
    agy_args: list[str] = []
    it = iter(argv)

    def _take(flag: str, inline: str | None) -> str:
        if inline is not None:
            return inline
        try:
            return next(it)
        except StopIteration:
            raise SystemExit(f"mitmagy: {flag} requires a value")

    for arg in it:
        if arg == "--":
            agy_args.extend(it)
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
            agy_args.append(arg)

    return opts, agy_args


def resolve_profile(opts: RunOptions, *, user_profiles_dir: Path | None = None) -> Profile:
    """Resolve base profile from CLI flags and apply any inline overrides."""
    chosen = [name for name, active in (("bare", opts.bare), ("web", opts.web), ("passthrough", opts.passthrough)) if active]
    if opts.profile is not None:
        chosen.append(opts.profile)
    if len(chosen) > 1:
        raise SystemExit(f"mitmagy: choose only one mode/profile, got: {', '.join(chosen)}")

    profile_name = chosen[0] if chosen else "code"
    try:
        profile = load_profile(profile_name, user_profiles_dir=user_profiles_dir)
    except (KeyError, ValueError) as exc:
        raise SystemExit(f"mitmagy: {exc}")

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


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.1):
            return True
    except OSError:
        return False


def _mitmproxy_confdir() -> Path:
    return Path(os.environ.get("MITMPROXY_CONFDIR") or Path.home() / ".mitmproxy").expanduser()


def _ca_bundle(mitm_ca: Path, *, extra_ca: str | None = None) -> Path:
    """Atomically write certifi roots plus mitmproxy's CA for concurrent-safe SSL_CERT_FILE."""
    bundle = cache_dir() / "ca.pem"
    bundle.parent.mkdir(parents=True, exist_ok=True)
    parts = [Path(certifi.where()).read_text()]
    if extra_ca and Path(extra_ca).is_file():
        parts.append(Path(extra_ca).read_text())
    parts.append(mitm_ca.read_text())
    tmp = bundle.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text("\n".join(parts))
    tmp.replace(bundle)
    return bundle


def _resolve_upstream(env: Mapping[str, str]) -> tuple[str | None, str | None]:
    """Resolve upstream HTTPS proxy and CA bundle, bypassing any enclosing mitmagy proxy."""
    raw_proxy = env.get("HTTPS_PROXY") or env.get("https_proxy") or ""
    outer_proxy = env.get("MITMAGY_PROXY", "")
    if raw_proxy and outer_proxy and raw_proxy == outer_proxy:
        upstream = env.get("MITMAGY_UPSTREAM_PROXY") or None
    else:
        upstream = raw_proxy or None

    raw_ca = env.get("SSL_CERT_FILE") or ""
    outer_ca = env.get("MITMAGY_CA_BUNDLE", "")
    if raw_ca and outer_ca and raw_ca == outer_ca:
        upstream_ca = env.get("MITMAGY_UPSTREAM_SSL_CERT_FILE") or None
    else:
        upstream_ca = raw_ca or None

    return upstream, upstream_ca


def _merge_no_proxy(existing: str) -> str:
    entries = [e.strip() for e in existing.split(",") if e.strip()]
    for host in ("localhost", "127.0.0.1", "::1"):
        if host not in entries:
            entries.append(host)
    return ",".join(entries)


def _prepare_log(dump: Path) -> Path:
    """Create a per-PID log file, update `mitm.log` symlink, and prune old logs."""
    log_path = dump / f"mitm-{os.getpid()}.log"
    old_logs = sorted(dump.glob("mitm-*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    for stale in old_logs[4:]:
        stale.unlink(missing_ok=True)
    link = dump / "mitm.log"
    tmp_link = dump / f".mitm.{os.getpid()}.link"
    tmp_link.symlink_to(log_path.name)
    tmp_link.replace(link)
    return log_path


def _prepare_isolated_workspace() -> Path:
    workspace = data_dir() / "bare-workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    # Remove legacy custom-agent definition if present so agy runs as the standard default agent.
    legacy_agent = workspace / ".agents" / "agents" / "bare.md"
    legacy_agent.unlink(missing_ok=True)
    return workspace


def _stop_process(proc: subprocess.Popen[bytes] | subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _report_session_issues(
    *,
    profile: Profile,
    agy_args: list[str],
    agy_rc: int,
    elapsed: float,
    proxy_dead_rc: int | None,
    status_path: Path,
    dump: Path,
    log_path: Path,
) -> None:
    """Surface proxy crashes, zero-interception runs, and recorded session warnings on stderr."""
    status_data: dict[str, object] | None = None
    if status_path.is_file():
        try:
            loaded = json.loads(status_path.read_text())
            if isinstance(loaded, dict):
                status_data = loaded
        except ValueError:
            pass

    warnings: list[dict[str, object]] = []
    if status_data and isinstance(status_data.get("warnings"), list):
        warnings = [w for w in status_data["warnings"] if isinstance(w, dict)]

    exit_alerts: list[Alert] = []
    if proxy_dead_rc is not None:
        exit_alerts.append(
            Alert(
                code="proxy_crashed",
                title="mitmproxy exited unexpectedly",
                detail=f"mitmdump exited with code {proxy_dead_rc} during the session. See {log_path}",
                severity="error",
            )
        )
    elif status_data is not None and agy_rc == 0:
        chat_requests = int(status_data.get("chat_requests", 0))
        connect_hosts = status_data.get("connect_hosts", [])
        has_connects = isinstance(connect_hosts, list) and len(connect_hosts) > 0
        is_prompt_run = any(a in ("-p", "--prompt") or a.startswith("--prompt=") for a in agy_args)
        is_meta_run = any(a in ("-h", "--help", "-v", "--version") for a in agy_args)
        if chat_requests == 0 and is_prompt_run and not warnings:
            exit_alerts.append(
                Alert(
                    code="zero_intercepted",
                    title="No chat requests intercepted",
                    detail=(
                        "Prompt run exited cleanly without intercepting any chat requests; "
                        "agy may have bypassed HTTPS_PROXY or changed its API host/endpoint."
                    ),
                )
            )
        elif chat_requests == 0 and not has_connects and not is_meta_run and elapsed >= 2.0 and not warnings:
            exit_alerts.append(
                Alert(
                    code="proxy_bypassed",
                    title="No traffic reached mitmagy proxy",
                    detail="agy made zero connections through mitmagy's proxy; agy may be ignoring HTTPS_PROXY.",
                )
            )

    if exit_alerts:
        now = time.time()
        for alert in exit_alerts:
            send_notification(alert, profile=profile.name, enabled=profile.notify, blocking=True)
            warnings.append(
                {
                    "code": alert.code,
                    "severity": alert.severity,
                    "title": alert.title,
                    "detail": alert.detail,
                    "count": 1,
                    "first_seen": now,
                    "last_seen": now,
                }
            )
        try:
            atomic_write_json(dump / "warnings.json", warnings)
        except OSError:
            pass

    if warnings:
        print(f"\nmitmagy ({profile.name}) recorded {len(warnings)} issue(s):", file=sys.stderr)
        for line in format_warning_lines(warnings):
            print(f"  {line}", file=sys.stderr)
        print(f"  Log: {log_path}", file=sys.stderr)


def run_session(profile: Profile, agy_args: list[str]) -> int:
    """Start mitmdump with `profile`, run `agy` through it, and tear the proxy down on exit."""
    dump = dump_dir(profile.name)
    dump.mkdir(parents=True, exist_ok=True)
    port = _free_port()
    log_path = _prepare_log(dump)
    status_path = dump / f".session-{os.getpid()}.json"
    status_path.unlink(missing_ok=True)
    confdir = _mitmproxy_confdir()
    mitm_ca = confdir / "mitmproxy-ca-cert.pem"

    mitm_cmd: list[str] = [
        str(MITMDUMP),
        "-q",
        "--listen-host",
        "127.0.0.1",
        "-p",
        str(port),
        "--set",
        f"confdir={confdir}",
        "--allow-hosts",
        MODEL_HOST,
        "-s",
        str(PACKAGE_DIR / "addon.py"),
    ]
    upstream, upstream_ca = _resolve_upstream(os.environ)
    if upstream:
        mitm_cmd.extend(["--mode", f"upstream:{upstream}"])
        if upstream_ca and Path(upstream_ca).is_file():
            mitm_cmd.extend(["--set", f"ssl_verify_upstream_trusted_ca={upstream_ca}"])

    caller_cwd = str(Path.cwd())
    mitm_env = {
        **os.environ,
        "MITMAGY_DUMP": str(dump),
        "MITMAGY_CWD": caller_cwd,
        "MITMAGY_CONFIG": json.dumps(profile.to_dict()),
        "MITMAGY_STATUS": str(status_path),
    }
    if upstream is None:
        mitm_env.pop("HTTPS_PROXY", None)
        mitm_env.pop("https_proxy", None)
    else:
        mitm_env["HTTPS_PROXY"] = upstream
        mitm_env.pop("https_proxy", None)

    with open(log_path, "w") as log_file:
        # Separate session keeps Ctrl+C aimed at agy from killing the proxy.
        proxy = subprocess.Popen(
            mitm_cmd,
            env=mitm_env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

    agy_proc: subprocess.Popen[bytes] | None = None
    agy_rc: int | None = None
    session_start: float | None = None
    proxy_dead_rc: int | None = None
    prev_handlers: dict[int, object] = {}

    def _on_signal(signum: int, _frame: object) -> None:
        if agy_proc is not None and agy_proc.poll() is None:
            agy_proc.terminate()
        raise SystemExit(128 + signum)

    for sig in (signal.SIGTERM, signal.SIGHUP):
        prev_handlers[sig] = signal.signal(sig, _on_signal)

    try:
        deadline = time.monotonic() + STARTUP_TIMEOUT_S
        listening_since: float | None = None
        while True:
            is_up = _listening(port) and mitm_ca.is_file() and mitm_ca.stat().st_size > 0
            if is_up and status_path.is_file():
                break
            if proxy.poll() is not None:
                detail = log_path.read_text().strip() or f"mitmdump exited with code {proxy.returncode}"
                print(f"mitmagy: proxy failed to start:\n{detail}", file=sys.stderr)
                return 1
            now = time.monotonic()
            if is_up:
                if listening_since is None:
                    listening_since = now
                elif now - listening_since >= ADDON_READY_GRACE_S:
                    detail = log_path.read_text().strip()
                    print(
                        f"mitmagy: proxy is listening on 127.0.0.1:{port}, but the mitmagy addon failed to initialize:\n{detail}",
                        file=sys.stderr,
                    )
                    return 1
            if now >= deadline:
                detail = log_path.read_text().strip()
                print(f"mitmagy: timed out waiting for proxy on 127.0.0.1:{port}\n{detail}", file=sys.stderr)
                return 1
            time.sleep(0.05)

        agy_cwd: Path | None = _prepare_isolated_workspace() if profile.isolated else None
        cmd = ["agy", *profile.agy_args, *agy_args]

        proxy_url = f"http://127.0.0.1:{port}"
        ca_bundle = str(_ca_bundle(mitm_ca, extra_ca=upstream_ca))
        no_proxy = _merge_no_proxy(os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or "")
        agy_env = {
            **os.environ,
            "HTTPS_PROXY": proxy_url,
            "SSL_CERT_FILE": ca_bundle,
            "NO_PROXY": no_proxy,
            "no_proxy": no_proxy,
            "MITMAGY_PROXY": proxy_url,
            "MITMAGY_CA_BUNDLE": ca_bundle,
        }
        agy_env.pop("https_proxy", None)
        if upstream:
            agy_env["MITMAGY_UPSTREAM_PROXY"] = upstream
        else:
            agy_env.pop("MITMAGY_UPSTREAM_PROXY", None)
        if upstream_ca:
            agy_env["MITMAGY_UPSTREAM_SSL_CERT_FILE"] = upstream_ca
        else:
            agy_env.pop("MITMAGY_UPSTREAM_SSL_CERT_FILE", None)
        if profile.skip_monitors:
            agy_env["AGY_CLI_DISABLE_SAFETY_FILTERING"] = "1"

        session_start = time.monotonic()
        try:
            agy_proc = subprocess.Popen(cmd, env=agy_env, cwd=agy_cwd)
        except FileNotFoundError:
            print("mitmagy: `agy` not found on PATH. Install the Antigravity CLI first.", file=sys.stderr)
            return 127

        while True:
            try:
                agy_rc = agy_proc.wait()
                return agy_rc
            except KeyboardInterrupt:
                # agy receives the same Ctrl+C from the foreground process group.
                pass
    finally:
        for sig, handler in prev_handlers.items():
            signal.signal(sig, handler)
        if session_start is not None:
            proxy_dead_rc = proxy.poll()
        _stop_process(proxy)
        if session_start is not None and agy_rc is not None:
            _report_session_issues(
                profile=profile,
                agy_args=agy_args,
                agy_rc=agy_rc,
                elapsed=time.monotonic() - session_start,
                proxy_dead_rc=proxy_dead_rc,
                status_path=status_path,
                dump=dump,
                log_path=log_path,
            )
        status_path.unlink(missing_ok=True)


def _cmd_stats(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="mitmagy stats", description="Show original vs rewritten request sizes and token usage")
    parser.add_argument("profile", nargs="?", default="code", help="Profile name (default: code)")
    args = parser.parse_args(argv)
    try:
        print(format_stats(args.profile))
    except FileNotFoundError as exc:
        print(f"mitmagy: {exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_diff(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="mitmagy diff", description="Render an HTML diff of the last original vs sent request")
    parser.add_argument("profile", nargs="?", default="code", help="Profile name (default: code)")
    parser.add_argument("-o", "--output", help="Output HTML path (default: cache dir diff.html)")
    parser.add_argument("--open", action="store_true", help="Open the HTML diff in the default browser")
    args = parser.parse_args(argv)
    try:
        html_doc = render_diff_html(args.profile)
    except FileNotFoundError as exc:
        print(f"mitmagy: {exc}", file=sys.stderr)
        return 1
    out = Path(args.output) if args.output else dump_dir(args.profile) / "diff.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html_doc)
    print(out)
    if args.open:
        webbrowser.open(out.resolve().as_uri())
    return 0


def _cmd_profiles(argv: list[str]) -> int:
    argparse.ArgumentParser(prog="mitmagy profiles", description="List built-in and custom YAML profiles").parse_args(argv)
    for profile, source in list_profiles():
        print(f"{profile.name:<14} [{source:<8}]  {profile.description}")
    print(f"\nCustom profiles directory: {profiles_dir()}")
    return 0


def _cmd_init(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="mitmagy init", description="Create a starter custom YAML profile")
    parser.add_argument("name", help="Name for the new profile (writes <name>.yaml)")
    parser.add_argument("--extends", default="code", help="Base profile to inherit from (default: code)")
    args = parser.parse_args(argv)
    try:
        path = scaffold_profile(args.name, extends=args.extends)
    except (KeyError, FileExistsError) as exc:
        print(f"mitmagy: {exc}", file=sys.stderr)
        return 1
    print(f"Created {path}")
    return 0


def _cmd_path(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="mitmagy path", description="Print the capture directory for a profile")
    parser.add_argument("profile", nargs="?", default="code", help="Profile name (default: code)")
    args = parser.parse_args(argv)
    print(dump_dir(args.profile))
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

    if raw and raw[0] in ("-h", "--help"):
        print(HELP_TEXT, end="")
        sys.exit(0)
    if raw and raw[0] == "--version":
        print(f"mitmagy {__version__}")
        sys.exit(0)
    if raw and raw[0] in _SUBCOMMANDS:
        sys.exit(_SUBCOMMANDS[raw[0]](raw[1:]))

    opts, agy_args = parse_run_args(raw)
    profile = resolve_profile(opts)
    if opts.show_config:
        base = load_profile(profile.name) if profile.name in BUILTIN_PROFILES or (profiles_dir() / f"{profile.name}.yaml").is_file() else None
        print(profile.to_yaml(base=base), end="")
        sys.exit(0)
    sys.exit(run_session(profile, agy_args))
