"""Structured miss/failure alerts, per-session status tracking, and desktop notifications."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

Severity = Literal["warning", "error"]

_TRUTHY_ENV = {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Alert:
    code: str
    title: str
    detail: str
    severity: Severity = "warning"


def atomic_write_json(path: Path, data: Any) -> None:
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    tmp.replace(path)


def _desktop_command(alert: Alert, *, profile: str) -> list[str] | None:
    title = f"mitmagent ({profile}): {alert.title}"
    body = alert.detail

    if sys.platform.startswith("linux"):
        if not any(os.environ.get(k) for k in ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS")):
            return None
        notify_send = shutil.which("notify-send")
        if not notify_send:
            return None
        urgency = "critical" if alert.severity == "error" else "normal"
        return [notify_send, "--app-name=mitmagent", f"--urgency={urgency}", title, body]

    if sys.platform == "darwin":
        osascript = shutil.which("osascript")
        if not osascript:
            return None
        return [
            osascript,
            "-e",
            "on run argv\n  display notification (item 2 of argv) with title (item 1 of argv)\nend run",
            title,
            body,
        ]

    return None


def notifications_enabled(profile_notify: bool = True) -> bool:
    if not profile_notify:
        return False
    disable = os.environ.get("MITMAGENT_NO_NOTIFY", "").strip().lower()
    if disable in _TRUTHY_ENV:
        return False
    return True


def _run_notify_cmd(cmd: list[str]) -> None:
    try:
        subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5.0,
            check=False,
        )
    except Exception:
        pass


def send_notification(
    alert: Alert,
    *,
    profile: str,
    enabled: bool = True,
    blocking: bool = False,
) -> bool:
    """Send a best-effort desktop notification without ever raising or blocking mitmproxy."""
    if not notifications_enabled(enabled):
        return False
    cmd = _desktop_command(alert, profile=profile)
    if cmd is None:
        return False
    if blocking:
        _run_notify_cmd(cmd)
    else:
        threading.Thread(target=_run_notify_cmd, args=(cmd,), daemon=True).start()
    return True


def format_warning_lines(warnings: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for entry in warnings:
        sev = str(entry.get("severity", "warning")).upper()
        title = str(entry.get("title", entry.get("code", "issue")))
        detail = str(entry.get("detail", ""))
        count = int(entry.get("count", 1))
        suffix = f" (x{count})" if count > 1 else ""
        lines.append(f"[{sev}] {title}{suffix}: {detail}" if detail else f"[{sev}] {title}{suffix}")
    return lines


class SessionTracker:
    """Tracks per-session interception counts and deduplicated alerts."""

    def __init__(
        self,
        *,
        profile: str,
        dump: Path,
        status_path: Path | None = None,
        notify: bool = True,
    ) -> None:
        self.profile = profile
        self.dump = dump
        self.status_path = status_path
        self.notify = notify
        self.ready = False
        self.connect_hosts: list[str] = []
        self._connect_host_set: set[str] = set()
        self.model_requests = 0
        self.chat_requests = 0
        self.monitors_skipped = 0
        self._warnings: dict[str, dict[str, Any]] = {}

    def warnings_list(self) -> list[dict[str, Any]]:
        return list(self._warnings.values())

    def snapshot(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "profile": self.profile,
            "connect_hosts": list(self.connect_hosts),
            "model_requests": self.model_requests,
            "chat_requests": self.chat_requests,
            "monitors_skipped": self.monitors_skipped,
            "warnings": self.warnings_list(),
        }

    def _flush_status(self) -> None:
        if self.status_path is None:
            return
        try:
            atomic_write_json(self.status_path, self.snapshot())
        except OSError as exc:
            print(f"[mitmagent] failed to write status file: {exc}", file=sys.stderr)

    def _flush_warnings(self) -> None:
        try:
            atomic_write_json(self.dump / "warnings.json", self.warnings_list())
        except OSError as exc:
            print(f"[mitmagent] failed to write warnings.json: {exc}", file=sys.stderr)

    def mark_ready(self) -> None:
        self.ready = True
        self._flush_status()

    def record_connect(self, host: str) -> None:
        if host and host not in self._connect_host_set:
            self._connect_host_set.add(host)
            self.connect_hosts.append(host)
            self._flush_status()

    def record_model_request(self) -> None:
        self.model_requests += 1
        self._flush_status()

    def record_chat_request(self) -> None:
        self.chat_requests += 1
        self._flush_status()
        self._flush_warnings()

    def record_monitor_skipped(self) -> None:
        self.monitors_skipped += 1
        self._flush_status()

    def emit(self, alert: Alert, *, dedup_key: str = "") -> bool:
        """Record, log, and (on first occurrence per session) notify about an alert."""
        now = time.time()
        key = f"{alert.code}:{dedup_key}" if dedup_key else alert.code
        is_new = key not in self._warnings
        if is_new:
            self._warnings[key] = {
                "code": alert.code,
                "severity": alert.severity,
                "title": alert.title,
                "detail": alert.detail,
                "count": 1,
                "first_seen": now,
                "last_seen": now,
            }
        else:
            entry = self._warnings[key]
            entry["count"] = int(entry["count"]) + 1
            entry["detail"] = alert.detail
            entry["last_seen"] = now

        print(
            f"[mitmagent] {alert.severity.upper()} {alert.code}: {alert.title} — {alert.detail}",
            file=sys.stderr,
            flush=True,
        )
        self._flush_status()
        self._flush_warnings()
        if is_new:
            send_notification(alert, profile=self.profile, enabled=self.notify)
        return is_new
