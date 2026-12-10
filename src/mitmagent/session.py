"""Launch a native CLI with a local TLS proxy and supervise their lifetimes."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path

import certifi

from mitmagent.alerts import (
    Alert,
    atomic_write_json,
    format_warning_lines,
    send_notification,
)
from mitmagent.capture import finish_run, run_info, start_run
from mitmagent.config import PACKAGE_DIR, Profile, data_dir, dump_dir
from mitmagent.harnesses import protocol

MITMDUMP = Path(sys.executable).parent / "mitmdump"
STARTUP_TIMEOUT_S = 15.0
ADDON_READY_GRACE_S = 3.0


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


def _ca_bundle(mitm_ca: Path, bundle: Path, *extra_roots: str | None) -> Path:
    """Combine native and inherited trust roots with the local public CA."""
    parts = [Path(certifi.where()).read_text()]
    for path in dict.fromkeys(extra_roots):
        if path and Path(path).is_file():
            parts.append(Path(path).read_text())
    parts.append(mitm_ca.read_text())
    bundle.write_text("\n".join(parts))
    return bundle


def _resolve_upstream(env: Mapping[str, str]) -> tuple[str | None, str | None]:
    """Resolve upstream HTTPS proxy and CA bundle, bypassing any enclosing mitmagent proxy."""
    raw_proxy = env.get("HTTPS_PROXY") or env.get("https_proxy") or ""
    outer_proxy = env.get("MITMAGENT_PROXY", "")
    if raw_proxy and outer_proxy and raw_proxy == outer_proxy:
        upstream = env.get("MITMAGENT_UPSTREAM_PROXY") or None
    else:
        upstream = raw_proxy or None

    raw_ca = env.get("SSL_CERT_FILE") or ""
    outer_ca = env.get("MITMAGENT_CA_BUNDLE", "")
    if raw_ca and outer_ca and raw_ca == outer_ca:
        upstream_ca = env.get("MITMAGENT_UPSTREAM_SSL_CERT_FILE") or None
    else:
        upstream_ca = raw_ca or None

    return upstream, upstream_ca


def _merge_no_proxy(existing: str) -> str:
    entries = [e.strip() for e in existing.split(",") if e.strip()]
    for host in ("localhost", "127.0.0.1", "::1"):
        if host not in entries:
            entries.append(host)
    return ",".join(entries)


def _prepare_isolated_workspace(harness: str) -> Path:
    workspace = (data_dir() / harness) / "bare-workspace"
    workspace.mkdir(parents=True, exist_ok=True)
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
    native_args: list[str],
    native_rc: int,
    harness: str,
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
    elif status_data is not None and native_rc == 0:
        chat_requests = int(status_data.get("chat_requests", 0))
        # Inference requests the adapter left alone on purpose, such as Codex title threads, count as reached.
        model_requests = int(status_data.get("model_requests", 0))
        connect_hosts = status_data.get("connect_hosts", [])
        has_connects = isinstance(connect_hosts, list) and len(connect_hosts) > 0
        is_prompt_run = any(
            a in ("-p", "--prompt", "--print") or a.startswith(("--prompt=", "--print=")) for a in native_args
        )
        if harness == "codex":
            is_prompt_run = any(a in ("exec", "e") for a in native_args)
        is_meta_run = any(a in ("-h", "--help", "-v", "--version") for a in native_args)
        if model_requests == 0 and is_prompt_run and not warnings:
            exit_alerts.append(
                Alert(
                    code="zero_intercepted",
                    title="No chat requests intercepted",
                    detail=(
                        "Prompt run exited cleanly without intercepting any chat requests; "
                        f"{harness} may have bypassed HTTPS_PROXY or changed its API host/endpoint."
                    ),
                )
            )
        elif chat_requests == 0 and not has_connects and not is_meta_run and elapsed >= 2.0 and not warnings:
            exit_alerts.append(
                Alert(
                    code="proxy_bypassed",
                    title="No traffic reached mitmagent proxy",
                    detail=f"{harness} made no connections through the proxy.",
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
        print(f"\nmitmagent ({profile.name}) recorded {len(warnings)} issue(s):", file=sys.stderr)
        for line in format_warning_lines(warnings):
            print(f"  {line}", file=sys.stderr)
        print(f"  Log: {log_path}", file=sys.stderr)


def real_binary(harness: str) -> str:
    """Skip every symlink to this launcher, including symlinks earlier on PATH."""
    launcher = Path(sys.argv[0])
    for directory in os.get_exec_path():
        candidate = Path(directory) / harness
        if candidate.is_file() and os.access(candidate, os.X_OK):
            if candidate.resolve().name == "mitmagent" or (launcher.is_file() and candidate.samefile(launcher)):
                continue
            return str(candidate.absolute())
    raise FileNotFoundError(f"native {harness} executable not found on PATH")


def run_session(profile: Profile, native_args: list[str], harness: str) -> int:
    """Launch the selected CLI through a loopback proxy and propagate its exit status."""
    try:
        binary = real_binary(harness)
    except FileNotFoundError as exc:
        print(f"mitmagent: {exc}", file=sys.stderr)
        return 127
    if native_args in (["--help"], ["-h"], ["--version"]):
        return subprocess.call([binary, *native_args])
    dump = start_run(
        dump_dir(profile.name, harness), {"harness": harness, "profile": profile.name, "cwd": str(Path.cwd())}
    )
    port = _free_port()
    log_path = dump / "mitm.log"
    status_path = dump / ".status.json"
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
        protocol(harness).HOSTS,
        "-s",
        str(PACKAGE_DIR / "addon.py"),
    ]
    upstream, upstream_ca = _resolve_upstream(os.environ)
    if upstream:
        mitm_cmd.extend(["--mode", f"upstream:{upstream}"])
        if upstream_ca and Path(upstream_ca).is_file():
            mitm_cmd.extend(["--set", f"ssl_verify_upstream_trusted_ca={upstream_ca}"])

    caller_cwd = str(Path.cwd())
    adapter = protocol(harness)
    child_cwd: Path | None = _prepare_isolated_workspace(harness) if profile.isolated else None
    # Resolve native options first so the addon can check requests against what the CLI was launched with.
    launch_env: dict[str, str] = {}
    launch_args = adapter.launch(profile, [*profile.harness_args, *native_args], launch_env, str(child_cwd or caller_cwd))
    (dump / "run.json").write_text(json.dumps({**run_info(dump), "args": launch_args}))
    mitm_env = {
        **os.environ,
        "MITMAGENT_HARNESS": harness,
        "MITMAGENT_PUBLISH_RUN": "1",
        "MITMAGENT_DUMP": str(dump),
        "MITMAGENT_CWD": caller_cwd,
        "MITMAGENT_CONFIG": json.dumps(profile.to_dict()),
        "MITMAGENT_STATUS": str(status_path),
        "MITMAGENT_ARGS": json.dumps(launch_args),
    }
    if upstream is None:
        mitm_env.pop("HTTPS_PROXY", None)
        mitm_env.pop("https_proxy", None)
    else:
        mitm_env["HTTPS_PROXY"] = upstream
        mitm_env.pop("https_proxy", None)

    with open(log_path, "w") as log_file:
        # Separate session keeps Ctrl+C aimed at the CLI from killing the proxy.
        proxy = subprocess.Popen(
            mitm_cmd,
            env=mitm_env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

    client: subprocess.Popen[bytes] | None = None
    native_rc: int | None = None
    session_start: float | None = None
    proxy_dead_rc: int | None = None
    prev_handlers: dict[int, object] = {}

    def _on_signal(signum: int, _frame: object) -> None:
        if client is not None and client.poll() is None:
            client.send_signal(signum)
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
                print(f"mitmagent: proxy failed to start:\n{detail}", file=sys.stderr)
                return 1
            now = time.monotonic()
            if is_up:
                if listening_since is None:
                    listening_since = now
                elif now - listening_since >= ADDON_READY_GRACE_S:
                    detail = log_path.read_text().strip()
                    print(
                        f"mitmagent: proxy is listening on 127.0.0.1:{port}, but the mitmagent addon failed to initialize:\n{detail}",
                        file=sys.stderr,
                    )
                    return 1
            if now >= deadline:
                detail = log_path.read_text().strip()
                print(f"mitmagent: timed out waiting for proxy on 127.0.0.1:{port}\n{detail}", file=sys.stderr)
                return 1
            time.sleep(0.05)

        proxy_url = f"http://127.0.0.1:{port}"
        trust_var = adapter.CA_ENV
        bundle_path = dump / ".ca.pem"
        ca_bundle = str(
            _ca_bundle(mitm_ca, bundle_path, upstream_ca, os.environ.get(trust_var) if trust_var else None)
        )
        no_proxy = _merge_no_proxy(os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or "")
        child_env = {
            **os.environ,
            "HTTPS_PROXY": proxy_url,
            "SSL_CERT_FILE": ca_bundle,
            "NO_PROXY": no_proxy,
            "no_proxy": no_proxy,
            "MITMAGENT_PROXY": proxy_url,
            "MITMAGENT_CA_BUNDLE": ca_bundle,
        }
        child_env.pop("https_proxy", None)
        if upstream:
            child_env["MITMAGENT_UPSTREAM_PROXY"] = upstream
        else:
            child_env.pop("MITMAGENT_UPSTREAM_PROXY", None)
        if upstream_ca:
            child_env["MITMAGENT_UPSTREAM_SSL_CERT_FILE"] = upstream_ca
        else:
            child_env.pop("MITMAGENT_UPSTREAM_SSL_CERT_FILE", None)
        if trust_var:
            child_env[trust_var] = ca_bundle
        child_env.update(launch_env)
        cmd = [binary, *launch_args]

        session_start = time.monotonic()
        try:
            client = subprocess.Popen(cmd, env=child_env, cwd=child_cwd)
        except FileNotFoundError:
            print(f"mitmagent: unable to launch {binary}", file=sys.stderr)
            return 127

        while True:
            try:
                native_rc = client.wait(timeout=1)
                return native_rc if native_rc >= 0 else 128 - native_rc
            except subprocess.TimeoutExpired:
                if proxy.poll() is not None:
                    _stop_process(client)
                    native_rc = client.returncode
                    return 1
            except KeyboardInterrupt:
                # The CLI receives the same Ctrl+C from the foreground process group.
                pass
    finally:
        for sig, handler in prev_handlers.items():
            signal.signal(sig, handler)
        if session_start is not None:
            proxy_dead_rc = proxy.poll()
        if client is not None:
            _stop_process(client)
        _stop_process(proxy)
        if session_start is not None and native_rc is not None:
            _report_session_issues(
                harness=harness,
                profile=profile,
                native_args=native_args,
                native_rc=native_rc,
                elapsed=time.monotonic() - session_start,
                proxy_dead_rc=proxy_dead_rc,
                status_path=status_path,
                dump=dump,
                log_path=log_path,
            )
        status_path.unlink(missing_ok=True)
        (dump / ".ca.pem").unlink(missing_ok=True)
        finish_run(dump)
