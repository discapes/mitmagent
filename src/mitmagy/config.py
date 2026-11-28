"""Profile definitions, built-in presets, XDG paths, and YAML profile loading."""

from __future__ import annotations

import io
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Literal

from ruamel.yaml import YAML

PACKAGE_DIR = Path(__file__).parent

# Only Google's Code Assist model endpoint is decrypted. All other HTTPS traffic (including
# commands run by the coding agent) tunnels untouched with its own TLS verification.
MODEL_HOST = r"(?:[a-z0-9-]+\.)?cloudcode-pa\.googleapis\.com"

SystemMode = Literal["replace", "strip", "passthrough"]
StripSystemMessages = Literal["none", "nudges", "all"]

DEFAULT_CODE_DROP_TOOLS = [
    "update_steps",
    "update_focus",
    "send_message",
    "schedule",
    "invoke_subagent",
    "define_subagent",
    "manage_subagents",
    "run_workflow",
    "swarm",
    "list_plugin_accounts",
    "search_marketplace",
]


def cache_dir() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "mitmagy"


def data_dir() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "mitmagy"


def config_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "mitmagy"


def profiles_dir() -> Path:
    return config_dir() / "profiles"


def dump_dir(profile_name: str) -> Path:
    return cache_dir() / profile_name


@dataclass
class Profile:
    name: str
    description: str = ""
    system_mode: SystemMode = "passthrough"
    system_prompt: str | None = None
    system_file: str | None = None
    system_append: str | None = None
    include_rules: bool = True
    include_skills: bool = True
    drop_skills: list[str] = field(default_factory=list)
    drop_builtin_skills: bool = False
    keep_tools: list[str] | None = None
    drop_tools: list[str] = field(default_factory=list)
    keep_mcp_tools: bool = True
    strip_tools: bool = False
    trim_tool_schemas: bool = False
    unwrap_user_messages: bool = True
    strip_system_messages: StripSystemMessages = "none"
    skip_monitors: bool = False
    isolated: bool = False
    notify: bool = True
    agy_args: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_yaml(self, *, base: Profile | None = None) -> str:
        yaml = YAML()
        yaml.default_flow_style = False
        buf = io.StringIO()
        if base is not None:
            base_dict = base.to_dict()
            data: dict[str, Any] = {"extends": base.name}
            for k, v in self.to_dict().items():
                if k == "name":
                    continue
                if v != base_dict.get(k):
                    data[k] = v
        else:
            data = {k: v for k, v in self.to_dict().items() if k != "name" and v is not None}
        yaml.dump(data, buf)
        return buf.getvalue()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Profile:
        valid = {f.name for f in fields(cls)}
        unknown = sorted(set(data) - valid)
        if unknown:
            raise ValueError(f"Unknown profile field(s): {', '.join(unknown)}")
        return cls(**data)


BUILTIN_PROFILES: dict[str, Profile] = {
    "code": Profile(
        name="code",
        description="Default lean coding agent: minimal prompt, 7 core tools + MCP, trimmed schemas, user rules and skills",
        system_mode="replace",
        system_file=str(PACKAGE_DIR / "prompts" / "code.md"),
        include_rules=True,
        include_skills=True,
        drop_tools=list(DEFAULT_CODE_DROP_TOOLS),
        keep_mcp_tools=True,
        trim_tool_schemas=True,
        unwrap_user_messages=True,
        strip_system_messages="nudges",
        skip_monitors=True,
    ),
    "bare": Profile(
        name="bare",
        description="Bare model chat: zero system prompt, zero tools, zero injected context, isolated session",
        system_mode="strip",
        include_rules=False,
        include_skills=False,
        strip_tools=True,
        unwrap_user_messages=True,
        strip_system_messages="all",
        skip_monitors=True,
        isolated=True,
    ),
    "web": Profile(
        name="web",
        description="Bare model chat with web search: zero system prompt, search_web tool only, isolated session",
        system_mode="strip",
        include_rules=False,
        include_skills=False,
        keep_tools=["search_web"],
        keep_mcp_tools=False,
        unwrap_user_messages=True,
        strip_system_messages="all",
        skip_monitors=True,
        isolated=True,
    ),
    "passthrough": Profile(
        name="passthrough",
        description="Unmodified agy requests recorded for inspection and diffing",
        system_mode="passthrough",
        unwrap_user_messages=False,
        strip_system_messages="none",
    ),
}

_ALLOWED_PROFILE_KEYS = {f.name for f in fields(Profile)} | {"extends"}
_VALID_SYSTEM_MODES = {"replace", "strip", "passthrough"}
_VALID_STRIP_SYS_MSGS = {"none", "nudges", "all"}


def _read_yaml(path: Path) -> dict[str, Any]:
    yaml = YAML(typ="safe")
    raw = yaml.load(path.read_text())
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"Profile {path} must be a YAML mapping")
    return raw


def _validate_profile(profile: Profile) -> Profile:
    if profile.system_mode not in _VALID_SYSTEM_MODES:
        raise ValueError(f"Invalid system_mode {profile.system_mode!r}; expected one of {sorted(_VALID_SYSTEM_MODES)}")
    if profile.strip_system_messages not in _VALID_STRIP_SYS_MSGS:
        raise ValueError(
            f"Invalid strip_system_messages {profile.strip_system_messages!r}; "
            f"expected one of {sorted(_VALID_STRIP_SYS_MSGS)}"
        )
    return profile


def _resolve_system_file(value: str | None, base_dir: Path) -> str | None:
    if value is None:
        return None
    p = Path(value).expanduser()
    if not p.is_absolute():
        p = (base_dir / p).resolve()
    return str(p)


def load_profile(
    name: str,
    *,
    user_profiles_dir: Path | None = None,
    _stack: tuple[str, ...] = (),
    _builtin_only: bool = False,
) -> Profile:
    """Load a built-in or user YAML profile, resolving `extends` inheritance."""
    if not _builtin_only and name in _stack:
        chain = " -> ".join([*_stack, name])
        raise ValueError(f"Cyclic profile inheritance: {chain}")

    pdir = user_profiles_dir if user_profiles_dir is not None else profiles_dir()
    yaml_path = pdir / f"{name}.yaml"

    if not _builtin_only and yaml_path.is_file():
        raw = _read_yaml(yaml_path)
        unknown = sorted(set(raw) - _ALLOWED_PROFILE_KEYS)
        if unknown:
            raise ValueError(f"Unknown key(s) in {yaml_path}: {', '.join(unknown)}")

        parent_name = raw.pop("extends", None)
        if parent_name is not None:
            parent = load_profile(
                parent_name,
                user_profiles_dir=pdir,
                _stack=(*_stack, name),
                _builtin_only=(parent_name == name and parent_name in BUILTIN_PROFILES),
            )
            merged = parent.to_dict()
        else:
            merged = Profile(name=name).to_dict()

        if "system_file" in raw:
            raw["system_file"] = _resolve_system_file(raw["system_file"], yaml_path.parent)
            raw.setdefault("system_prompt", None)
        if "system_prompt" in raw and raw["system_prompt"] is not None:
            raw.setdefault("system_file", None)

        merged.update(raw)
        merged["name"] = name
        return _validate_profile(Profile.from_dict(merged))

    if name in BUILTIN_PROFILES:
        return Profile.from_dict(BUILTIN_PROFILES[name].to_dict())

    available = ", ".join(list_profile_names(user_profiles_dir=pdir))
    raise KeyError(f"Unknown profile {name!r}. Available profiles: {available}")


def list_profile_names(*, user_profiles_dir: Path | None = None) -> list[str]:
    pdir = user_profiles_dir if user_profiles_dir is not None else profiles_dir()
    names = list(BUILTIN_PROFILES)
    if pdir.is_dir():
        for p in sorted(pdir.glob("*.yaml")):
            if p.stem not in names:
                names.append(p.stem)
    return names


def list_profiles(*, user_profiles_dir: Path | None = None) -> list[tuple[Profile, str]]:
    """Return `(profile, source)` pairs where source is 'built-in', 'override', or 'custom'."""
    pdir = user_profiles_dir if user_profiles_dir is not None else profiles_dir()
    result: list[tuple[Profile, str]] = []
    for name in list_profile_names(user_profiles_dir=pdir):
        has_file = (pdir / f"{name}.yaml").is_file()
        in_builtin = name in BUILTIN_PROFILES
        source = "override" if (has_file and in_builtin) else ("custom" if has_file else "built-in")
        result.append((load_profile(name, user_profiles_dir=pdir), source))
    return result


def scaffold_profile(name: str, *, extends: str = "code", user_profiles_dir: Path | None = None) -> Path:
    """Create a starter YAML profile in the user's profiles directory."""
    pdir = user_profiles_dir if user_profiles_dir is not None else profiles_dir()
    if extends not in BUILTIN_PROFILES and not (pdir / f"{extends}.yaml").is_file():
        raise KeyError(f"Base profile {extends!r} does not exist")
    pdir.mkdir(parents=True, exist_ok=True)
    target = pdir / f"{name}.yaml"
    if target.exists():
        raise FileExistsError(f"Profile already exists: {target}")
    template = f"""# mitmagy profile: run with `mitmagy --profile {name}`
extends: {extends}
description: Custom profile based on {extends}

# Uncomment and adjust any settings you want to override:
# system_file: ./{name}.md
# system_append: |
#   Extra instructions appended to the system prompt.
# drop_builtin_skills: true
# keep_tools:
#   - read_file
#   - edit_file
#   - write_file
#   - run_command
#   - manage_task
#   - search_web
#   - ask_question
# keep_mcp_tools: true
# agy_args: []
"""
    target.write_text(template)
    return target
