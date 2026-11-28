from __future__ import annotations

from pathlib import Path

import pytest

from mitmagy.cli import _merge_no_proxy, parse_run_args, resolve_profile


def test_parse_run_args_forwards_agy_flags_and_double_dash():
    opts, agy_args = parse_run_args(
        ["--bare", "--system", "Be brief", "-p", "hi", "--model", "gemini-4-neon-high", "--", "--help"]
    )
    assert opts.bare is True
    assert opts.system == "Be brief"
    assert agy_args == ["-p", "hi", "--model", "gemini-4-neon-high", "--help"]


def test_parse_run_args_csv_and_short_profile_flag():
    opts, agy_args = parse_run_args(
        ["-P", "review", "--tools", "read_file,search_web", "--add-tools=schedule", "--drop-tools", "ask_question", "--no-mcp", "-c"]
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
        ["--add-tools", "schedule", "--drop-tools", "ask_question", "--no-builtin-skills", "--no-rules", "--append", "Focus on perf."]
    )
    prof = resolve_profile(opts, user_profiles_dir=tmp_path)
    assert prof.name == "code"
    assert "schedule" not in prof.drop_tools
    assert "ask_question" in prof.drop_tools
    assert prof.drop_builtin_skills is True
    assert prof.include_rules is False
    assert prof.system_append == "Focus on perf."


def test_resolve_profile_tools_allowlist_and_no_tools(tmp_path: Path):
    opts, _ = parse_run_args(["--tools", "read_file,schedule"])
    prof = resolve_profile(opts, user_profiles_dir=tmp_path)
    assert prof.keep_tools == ["read_file", "schedule"]
    assert "schedule" not in prof.drop_tools

    opts_none, _ = parse_run_args(["--no-tools"])
    prof_none = resolve_profile(opts_none, user_profiles_dir=tmp_path)
    assert prof_none.strip_tools is True


def test_resolve_profile_conflicting_modes_and_system_flags(tmp_path: Path):
    opts, _ = parse_run_args(["--bare", "--passthrough"])
    with pytest.raises(SystemExit, match="only one"):
        resolve_profile(opts, user_profiles_dir=tmp_path)

    prompt = tmp_path / "p.md"
    prompt.write_text("hi")
    opts_both, _ = parse_run_args(["--system", "a", "--system-file", str(prompt)])
    with pytest.raises(SystemExit, match="not both"):
        resolve_profile(opts_both, user_profiles_dir=tmp_path)


def test_show_config_yaml_roundtrips(tmp_path: Path):
    from mitmagy.config import load_profile

    base = load_profile("code", user_profiles_dir=tmp_path)
    opts, _ = parse_run_args(["--tools", "read_file", "--no-builtin-skills", "--show-config"])
    prof = resolve_profile(opts, user_profiles_dir=tmp_path)
    yaml_text = prof.to_yaml(base=base)
    assert "extends: code" in yaml_text
    assert "system_file" not in yaml_text

    (tmp_path / "exported.yaml").write_text(yaml_text)
    reloaded = load_profile("exported", user_profiles_dir=tmp_path)
    assert reloaded.keep_tools == ["read_file"]
    assert reloaded.drop_builtin_skills is True
    assert reloaded.system_file == base.system_file


def test_merge_no_proxy_deduplicates():
    assert _merge_no_proxy("internal.corp,localhost") == "internal.corp,localhost,127.0.0.1,::1"
    assert _merge_no_proxy("") == "localhost,127.0.0.1,::1"
