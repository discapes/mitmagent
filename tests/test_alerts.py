from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from mitmagent.alerts import (
    Alert,
    SessionTracker,
    _desktop_command,
    format_warning_lines,
    notifications_enabled,
)


def test_session_tracker_deduplicates_notifications_and_persists_state(tmp_path: Path, capsys):
    status_path = tmp_path / ".session-1.json"
    tracker = SessionTracker(profile="code", dump=tmp_path, status_path=status_path, notify=True)
    tracker.mark_ready()

    status = json.loads(status_path.read_text())
    assert status["ready"] is True
    assert status["chat_requests"] == 0

    alert = Alert(code="user_unwrap_missed", title="Unwrap failed", detail="Unexpected trailing tag")
    with patch("mitmagent.alerts.send_notification") as mock_notify:
        assert tracker.emit(alert) is True
        assert tracker.emit(alert) is False
        assert mock_notify.call_count == 1

    saved_warnings = json.loads((tmp_path / "warnings.json").read_text())
    assert len(saved_warnings) == 1
    assert saved_warnings[0]["code"] == "user_unwrap_missed"
    assert saved_warnings[0]["count"] == 2

    err = capsys.readouterr().err
    assert "WARNING user_unwrap_missed" in err


def test_clean_chat_request_clears_stale_warnings_file(tmp_path: Path):
    (tmp_path / "warnings.json").write_text(json.dumps([{"code": "old", "title": "Stale", "detail": "old"}]))
    tracker = SessionTracker(profile="code", dump=tmp_path, status_path=tmp_path / ".s.json", notify=False)
    tracker.record_chat_request()
    assert json.loads((tmp_path / "warnings.json").read_text()) == []


def test_notifications_enabled_respects_profile_and_env(monkeypatch):
    monkeypatch.delenv("MITMAGENT_NO_NOTIFY", raising=False)
    assert notifications_enabled(True) is True
    assert notifications_enabled(False) is False

    monkeypatch.setenv("MITMAGENT_NO_NOTIFY", "1")
    assert notifications_enabled(True) is False


def test_desktop_command_linux_urgency_and_headless_skip(monkeypatch):
    monkeypatch.setattr("mitmagent.alerts.sys.platform", "linux")
    monkeypatch.setattr("mitmagent.alerts.shutil.which", lambda name: "/usr/bin/notify-send" if name == "notify-send" else None)

    for var in ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS"):
        monkeypatch.delenv(var, raising=False)
    assert _desktop_command(Alert("c", "T", "D"), profile="code") is None

    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
    warn_cmd = _desktop_command(Alert("c", "T", "D", severity="warning"), profile="code")
    assert warn_cmd == ["/usr/bin/notify-send", "--app-name=mitmagent", "--urgency=normal", "mitmagent (code): T", "D"]

    err_cmd = _desktop_command(Alert("c", "T", "D", severity="error"), profile="code")
    assert err_cmd == ["/usr/bin/notify-send", "--app-name=mitmagent", "--urgency=critical", "mitmagent (code): T", "D"]


def test_format_warning_lines():
    lines = format_warning_lines(
        [
            {"severity": "error", "title": "Rewrite failed", "detail": "boom", "count": 1},
            {"severity": "warning", "title": "Unwrap failed", "detail": "tag", "count": 3},
        ]
    )
    assert lines == [
        "[ERROR] Rewrite failed: boom",
        "[WARNING] Unwrap failed (x3): tag",
    ]
