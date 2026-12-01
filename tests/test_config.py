from __future__ import annotations

from pathlib import Path

import pytest

from mitmagent.config import list_profiles, load_profile, scaffold_profile


def test_load_builtin_profiles(tmp_path: Path):
    code = load_profile("code", harness="agy", user_profiles_dir=tmp_path)
    assert code.system_mode == "replace"
    assert code.trim_tool_schemas is True
    assert code.skip_monitors is True
    assert "swarm" not in code.keep_tools

    bare = load_profile("bare", harness="agy", user_profiles_dir=tmp_path)
    assert bare.system_mode == "strip"
    assert bare.strip_tools is True
    assert bare.skip_monitors is True
    assert bare.isolated is True

    web = load_profile("web", harness="agy", user_profiles_dir=tmp_path)
    assert web.system_mode == "strip"
    assert web.strip_tools is False
    assert web.keep_tools == ["search_web"]
    assert web.keep_mcp_tools is False
    assert web.include_rules is False
    assert web.include_skills is False
    assert web.strip_system_messages == "all"
    assert web.skip_monitors is True
    assert web.isolated is True

    pt = load_profile("passthrough", harness="agy", user_profiles_dir=tmp_path)
    assert pt.system_mode == "passthrough"
    assert pt.unwrap_user_messages is False
    assert pt.skip_monitors is False


def test_custom_yaml_profile_extends_code_and_resolves_relative_prompt(tmp_path: Path):
    prompt = tmp_path / "review.md"
    prompt.write_text("Review {cwd}")
    (tmp_path / "review.yaml").write_text(
        "extends: code\n"
        "description: Read-only code review\n"
        "system_file: ./review.md\n"
        "keep_tools:\n"
        "  - read_file\n"
        "  - search_web\n"
        "drop_builtin_skills: true\n"
    )
    prof = load_profile("review", harness="agy", user_profiles_dir=tmp_path)
    assert prof.name == "review"
    assert prof.system_mode == "replace"
    assert prof.system_file == str(prompt.resolve())
    assert prof.keep_tools == ["read_file", "search_web"]
    assert prof.drop_builtin_skills is True
    assert prof.trim_tool_schemas is True


def test_user_can_override_builtin_code_profile_via_extends(tmp_path: Path):
    (tmp_path / "code.yaml").write_text("extends: code\ndrop_builtin_skills: true\n")
    prof = load_profile("code", harness="agy", user_profiles_dir=tmp_path)
    assert prof.drop_builtin_skills is True
    assert prof.system_mode == "replace"
    sources = {p.name: src for p, src in list_profiles(harness="agy", user_profiles_dir=tmp_path)}
    assert sources["code"] == "override"


def test_cyclic_inheritance_raises(tmp_path: Path):
    (tmp_path / "a.yaml").write_text("extends: b\n")
    (tmp_path / "b.yaml").write_text("extends: a\n")
    with pytest.raises(ValueError, match="Cyclic"):
        load_profile("a", harness="agy", user_profiles_dir=tmp_path)


def test_unknown_yaml_key_fails_fast(tmp_path: Path):
    (tmp_path / "bad.yaml").write_text("extends: code\ndrop_tool:\n  - swarm\n")
    with pytest.raises(ValueError, match="drop_tool"):
        load_profile("bad", harness="agy", user_profiles_dir=tmp_path)


def test_scaffold_profile_creates_loadable_yaml(tmp_path: Path):
    created = scaffold_profile("minimal", extends="code", harness="agy", user_profiles_dir=tmp_path)
    assert created == tmp_path / "minimal.yaml"
    prof = load_profile("minimal", harness="agy", user_profiles_dir=tmp_path)
    assert prof.name == "minimal"
    assert prof.system_mode == "replace"
    with pytest.raises(FileExistsError):
        scaffold_profile("minimal", extends="code", harness="agy", user_profiles_dir=tmp_path)


def test_adapter_schema_rejects_foreign_fields_and_invalid_values(tmp_path):
    path = tmp_path / "review.yaml"
    for harness, setting in [("claude", "skip_monitors: true"), ("codex", "skip_monitors: true"), ("agy", "keep_tools: read_file")]:
        path.write_text("extends: code\n" + setting)
        with pytest.raises(ValueError, match=setting.split(":")[0]):
            load_profile("review", harness=harness, user_profiles_dir=tmp_path)
