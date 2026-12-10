from __future__ import annotations

from pathlib import Path

import pytest

from mitmagent.cli import parse_run_args, resolve_profile
from mitmagent.session import _merge_no_proxy, _report_session_issues, _resolve_upstream
from mitmagent.harnesses.agy import BUILTIN_PROFILES


def test_parse_run_args_forwards_agy_flags_and_double_dash():
    opts, agy_args = parse_run_args(
        ["--bare", "--system", "Be brief", "agy", "-p", "hi", "--model", "gemini-4-neon-high", "--", "--help"]
    )
    assert opts.bare is True
    assert opts.system == "Be brief"
    assert agy_args == ["-p", "hi", "--model", "gemini-4-neon-high", "--", "--help"]


def test_parse_run_args_csv_and_short_profile_flag():
    opts, agy_args = parse_run_args(
        ["-P", "review", "--tools", "read_file,search_web", "--add-tools=schedule", "--drop-tools", "ask_question", "--no-mcp", "agy", "-c"]
    )
    assert opts.profile == "review"
    assert opts.tools == ["read_file", "search_web"]
    assert opts.add_tools == ["schedule"]
    assert opts.drop_tools == ["ask_question"]
    assert opts.no_mcp is True
    assert agy_args == ["-c"]


def test_parse_run_args_missing_value_fails():
    with pytest.raises(SystemExit, match="requires a value"):
        parse_run_args(["--system"])


def test_resolve_profile_applies_inline_overrides(tmp_path: Path):
    opts, _ = parse_run_args(
        ["--add-tools", "schedule", "--drop-tools", "ask_question", "--no-builtin-skills", "--no-rules", "--append", "Focus on perf.", "agy"]
    )
    prof = resolve_profile(opts, user_profiles_dir=tmp_path)
    assert prof.name == "code"
    assert "schedule" not in prof.drop_tools
    assert "ask_question" in prof.drop_tools
    assert prof.drop_builtin_skills is True
    assert prof.include_rules is False
    assert prof.system_append == "Focus on perf."


def test_resolve_profile_tools_allowlist_and_no_tools(tmp_path: Path):
    opts, _ = parse_run_args(["--tools", "read_file,schedule", "agy"])
    prof = resolve_profile(opts, user_profiles_dir=tmp_path)
    assert prof.keep_tools == ["read_file", "schedule"]
    assert "schedule" not in prof.drop_tools

    opts_none, _ = parse_run_args(["--no-tools", "agy"])
    prof_none = resolve_profile(opts_none, user_profiles_dir=tmp_path)
    assert prof_none.strip_tools is True


def test_resolve_profile_conflicting_modes_and_system_flags(tmp_path: Path):
    opts, _ = parse_run_args(["--bare", "--passthrough", "agy"])
    with pytest.raises(SystemExit, match="only one"):
        resolve_profile(opts, user_profiles_dir=tmp_path)

    opts_bw, _ = parse_run_args(["--bare", "--web", "agy"])
    with pytest.raises(SystemExit, match="only one"):
        resolve_profile(opts_bw, user_profiles_dir=tmp_path)

    opts_web, agy_args = parse_run_args(["--web", "agy", "-p", "latest python"])
    prof_web = resolve_profile(opts_web, user_profiles_dir=tmp_path)
    assert prof_web.name == "web"
    assert prof_web.keep_tools == ["search_web"]
    assert prof_web.keep_mcp_tools is False
    assert prof_web.isolated is True
    assert agy_args == ["-p", "latest python"]

    prompt = tmp_path / "p.md"
    prompt.write_text("hi")
    opts_both, _ = parse_run_args(["--system", "a", "--system-file", str(prompt), "agy"])
    with pytest.raises(SystemExit, match="not both"):
        resolve_profile(opts_both, user_profiles_dir=tmp_path)


def test_show_config_yaml_roundtrips(tmp_path: Path):
    from mitmagent.config import load_profile

    base = load_profile("code", harness="agy", user_profiles_dir=tmp_path)
    opts, _ = parse_run_args(["--tools", "read_file", "--no-builtin-skills", "--show-config", "agy"])
    prof = resolve_profile(opts, user_profiles_dir=tmp_path)
    yaml_text = prof.to_yaml()
    assert "system_prompt:" in yaml_text
    assert "system_file" not in yaml_text

    (tmp_path / "exported.yaml").write_text(yaml_text)
    reloaded = load_profile("exported", harness="agy", user_profiles_dir=tmp_path)
    assert reloaded.keep_tools == ["read_file"]
    assert reloaded.drop_builtin_skills is True
    assert reloaded.system_prompt == Path(base.system_file).read_text()


def test_merge_no_proxy_deduplicates():
    assert _merge_no_proxy("internal.corp,localhost") == "internal.corp,localhost,127.0.0.1,::1"
    assert _merge_no_proxy("") == "localhost,127.0.0.1,::1"


def test_no_notify_flag_and_missing_yaml_system_file(tmp_path: Path):
    opts, _ = parse_run_args(["--no-notify", "agy"])
    prof = resolve_profile(opts, user_profiles_dir=tmp_path)
    assert prof.notify is False

    (tmp_path / "broken.yaml").write_text("extends: code\nsystem_file: ./does-not-exist.md\n")
    opts_broken, _ = parse_run_args(["-P", "broken", "agy"])
    with pytest.raises(SystemExit, match="system prompt file not found"):
        resolve_profile(opts_broken, user_profiles_dir=tmp_path)


def test_report_session_issues_surfaces_crash_zero_intercept_and_warnings(tmp_path: Path, capsys):
    import json

    prof = BUILTIN_PROFILES["code"]
    prof_no_notify = resolve_profile(parse_run_args(["--no-notify", "agy"])[0], user_profiles_dir=tmp_path)
    log_path = tmp_path / "mitm.log"
    status_path = tmp_path / ".session.json"

    # 1. Proxy crashed mid-session
    status_path.write_text(json.dumps({"ready": True, "connect_hosts": [], "chat_requests": 0, "warnings": []}))
    _report_session_issues(
        harness="agy",
        profile=prof_no_notify,
        native_args=[],
        native_rc=1,
        elapsed=5.0,
        proxy_dead_rc=2,
        status_path=status_path,
        dump=tmp_path,
        log_path=log_path,
    )
    assert "mitmproxy exited unexpectedly" in capsys.readouterr().err

    # 2. Prompt run (-p) finished 0 with zero chat requests intercepted
    _report_session_issues(
        harness="agy",
        profile=prof_no_notify,
        native_args=["-p", "hi"],
        native_rc=0,
        elapsed=1.0,
        proxy_dead_rc=None,
        status_path=status_path,
        dump=tmp_path,
        log_path=log_path,
    )
    assert "No chat requests intercepted" in capsys.readouterr().err

    # Prompt run whose inference requests the adapter deliberately passed through stays silent
    status_path.write_text(json.dumps({"ready": True, "connect_hosts": ["chatgpt.com"], "model_requests": 1, "chat_requests": 0, "warnings": []}))
    _report_session_issues(
        harness="codex",
        profile=prof_no_notify,
        native_args=["exec", "-"],
        native_rc=0,
        elapsed=1.0,
        proxy_dead_rc=None,
        status_path=status_path,
        dump=tmp_path,
        log_path=log_path,
    )
    assert capsys.readouterr().err == ""
    status_path.write_text(json.dumps({"ready": True, "connect_hosts": [], "chat_requests": 0, "warnings": []}))

    # 3. Normal interactive session that lasted >=2s with zero connections -> proxy_bypassed
    _report_session_issues(
        harness="agy",
        profile=prof_no_notify,
        native_args=[],
        native_rc=0,
        elapsed=3.5,
        proxy_dead_rc=None,
        status_path=status_path,
        dump=tmp_path,
        log_path=log_path,
    )
    assert "No traffic reached mitmagent proxy" in capsys.readouterr().err

    # 4. --help run with 0 connects should stay silent
    _report_session_issues(
        harness="agy",
        profile=prof_no_notify,
        native_args=["--help"],
        native_rc=0,
        elapsed=3.5,
        proxy_dead_rc=None,
        status_path=status_path,
        dump=tmp_path,
        log_path=log_path,
    )
    assert capsys.readouterr().err == ""
    assert prof.notify is True


def test_monitors_flags_override_profile(tmp_path: Path):
    prof_default = resolve_profile(parse_run_args(["agy"])[0], user_profiles_dir=tmp_path)
    assert prof_default.skip_monitors is True

    prof_enabled = resolve_profile(parse_run_args(["--monitors", "agy"])[0], user_profiles_dir=tmp_path)
    assert prof_enabled.skip_monitors is False

    prof_pt_disabled = resolve_profile(parse_run_args(["--passthrough", "--no-monitors", "agy"])[0], user_profiles_dir=tmp_path)
    assert prof_pt_disabled.skip_monitors is True


def test_resolve_upstream_bypasses_enclosing_mitmagent_proxy():
    # Plain environment
    assert _resolve_upstream({}) == (None, None)

    # Corporate upstream proxy + CA
    assert _resolve_upstream(
        {"HTTPS_PROXY": "http://corp:8080", "SSL_CERT_FILE": "/etc/ssl/corp.pem"}
    ) == ("http://corp:8080", "/etc/ssl/corp.pem")

    # Nested mitmagent with no original upstream -> connect directly, ignore outer mitmagent proxy & CA
    assert _resolve_upstream(
        {
            "HTTPS_PROXY": "http://127.0.0.1:41234",
            "MITMAGENT_PROXY": "http://127.0.0.1:41234",
            "SSL_CERT_FILE": "/cache/mitmagent/ca.pem",
            "MITMAGENT_CA_BUNDLE": "/cache/mitmagent/ca.pem",
        }
    ) == (None, None)

    # Nested mitmagent inside a corporate-proxied mitmagent -> chain directly to corporate upstream & CA
    assert _resolve_upstream(
        {
            "HTTPS_PROXY": "http://127.0.0.1:41234",
            "MITMAGENT_PROXY": "http://127.0.0.1:41234",
            "MITMAGENT_UPSTREAM_PROXY": "http://corp:8080",
            "SSL_CERT_FILE": "/cache/mitmagent/ca.pem",
            "MITMAGENT_CA_BUNDLE": "/cache/mitmagent/ca.pem",
            "MITMAGENT_UPSTREAM_SSL_CERT_FILE": "/etc/ssl/corp.pem",
        }
    ) == ("http://corp:8080", "/etc/ssl/corp.pem")

    # Explicit HTTPS_PROXY override inside a mitmagent session is respected
    assert _resolve_upstream(
        {
            "HTTPS_PROXY": "http://other:9090",
            "MITMAGENT_PROXY": "http://127.0.0.1:41234",
            "SSL_CERT_FILE": "/cache/mitmagent/ca.pem",
            "MITMAGENT_CA_BUNDLE": "/cache/mitmagent/ca.pem",
        }
    ) == ("http://other:9090", None)


def test_requires_selector_and_preserves_native_delimiter():
    with pytest.raises(SystemExit, match="select a harness"):
        parse_run_args(["--bare"])
    with pytest.raises(SystemExit, match="unknown wrapper argument"):
        parse_run_args(["-c"])
    opts, args = parse_run_args(["--system", "codex", "claude", "--", "--profile", "agy"])
    assert (opts.system, opts.harness, args) == ("codex", "claude", ["--", "--profile", "agy"])
