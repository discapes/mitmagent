"""Profile definitions, built-in presets, XDG paths, and YAML profile loading."""

from __future__ import annotations

import io
import os
import platform
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Literal

from ruamel.yaml import YAML

from mitmagy.harnesses import protocol

PACKAGE_DIR = Path(__file__).parent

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


def profiles_dir(harness: str = "agy") -> Path:
    base = config_dir() / "profiles"
    return base if harness == "agy" else base / harness


def validate_name(name: str) -> str:
    if not isinstance(name, str) or not name or Path(name).name != name or name in (".", ".."):
        raise ValueError(f"Invalid profile name: {name!r}")
    return name


def dump_dir(profile_name: str, harness: str = "agy") -> Path:
    base = cache_dir()
    return (base if harness == "agy" else base / harness) / validate_name(profile_name)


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
    harness_args: list[str] = field(default_factory=list)

    def allows_tool(self, name: str, *, external: bool, alias: str = "") -> bool:
        names = {name, alias} if alias else {name}
        if self.strip_tools or names.intersection(self.drop_tools):
            return False
        if self.keep_tools is not None and names.intersection(self.keep_tools):
            return True
        return self.keep_mcp_tools if external else self.keep_tools is None

    def prompt(self, cwd: str) -> str:
        text = Path(self.system_file).read_text() if self.system_file else self.system_prompt or ""
        return text.replace("{cwd}", cwd).replace("{os}", platform.system()).strip()

    def render(self, original: str, cwd: str) -> str:
        text = original if self.system_mode == "passthrough" else self.prompt(cwd)
        return "\n\n".join(filter(None, (text, self.system_append)))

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


def builtin_profiles(harness: str) -> dict[str, Profile]:
    if harness == "agy":
        return BUILTIN_PROFILES
    adapter = protocol(harness)
    code = Profile(
        name="code",
        description=f"Lean {harness} coding session with project rules, skills and MCP",
        system_mode="replace",
        system_prompt="You are a coding agent. Inspect the workspace, "
        "implement the user's request, and verify your changes.",
        keep_tools=list(adapter.CORE_TOOLS),
        trim_tool_schemas=harness == "codex",
    )
    bare = Profile(
        name="bare",
        description="Minimal prompt and tools, isolated workspace",
        system_mode="strip",
        include_rules=False,
        include_skills=False,
        strip_tools=True,
        keep_mcp_tools=False,
        isolated=True,
    )
    profiles = {
        "code": code,
        "bare": bare,
        "passthrough": Profile(name="passthrough", description="Capture native requests"),
    }
    if harness == "claude":
        profiles["web"] = replace(
            bare,
            name="web",
            strip_tools=False,
            keep_tools=["WebSearch"],
            description="Isolated web search session",
        )
    return profiles


_ALLOWED_PROFILE_KEYS = {f.name for f in fields(Profile)} | {"extends", "agy_args"}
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
        raise ValueError(
            f"Invalid system_mode {profile.system_mode!r}; expected one of {sorted(_VALID_SYSTEM_MODES)}"
        )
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
    harness: str = "agy",
    _stack: tuple[str, ...] = (),
    _builtin_only: bool = False,
) -> Profile:
    """Load a built-in or user YAML profile, resolving `extends` inheritance."""
    validate_name(name)
    presets = builtin_profiles(harness)
    if not _builtin_only and name in _stack:
        chain = " -> ".join([*_stack, name])
        raise ValueError(f"Cyclic profile inheritance: {chain}")

    pdir = user_profiles_dir if user_profiles_dir is not None else profiles_dir(harness)
    yaml_path = pdir / f"{name}.yaml"

    if not _builtin_only and yaml_path.is_file():
        raw = _read_yaml(yaml_path)
        allowed = _ALLOWED_PROFILE_KEYS
        if harness != "agy":
            allowed = allowed - {
                "agy_args",
                "unwrap_user_messages",
                "strip_system_messages",
                "drop_skills",
                "drop_builtin_skills",
                "skip_monitors",
            }
        if harness == "claude":
            allowed = allowed - {"trim_tool_schemas"}
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise ValueError(f"Unknown key(s) in {yaml_path}: {', '.join(unknown)}")

        if "agy_args" in raw:
            if harness != "agy" or "harness_args" in raw:
                raise ValueError("Use harness_args for the selected harness")
            raw["harness_args"] = raw.pop("agy_args")
        parent_name = raw.pop("extends", None)
        if parent_name is not None:
            parent = load_profile(
                parent_name,
                user_profiles_dir=pdir,
                harness=harness,
                _stack=(*_stack, name),
                _builtin_only=(parent_name == name and parent_name in presets),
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

    if name in presets:
        return Profile.from_dict(presets[name].to_dict())

    available = ", ".join(list_profile_names(user_profiles_dir=pdir, harness=harness))
    raise KeyError(f"Unknown profile {name!r}. Available profiles: {available}")


def list_profile_names(*, user_profiles_dir: Path | None = None, harness: str = "agy") -> list[str]:
    pdir = user_profiles_dir if user_profiles_dir is not None else profiles_dir(harness)
    names = list(builtin_profiles(harness))
    if pdir.is_dir():
        for p in sorted(pdir.glob("*.yaml")):
            if p.stem not in names:
                names.append(p.stem)
    return names


def list_profiles(*, user_profiles_dir: Path | None = None, harness: str = "agy") -> list[tuple[Profile, str]]:
    """Return `(profile, source)` pairs where source is 'built-in', 'override', or 'custom'."""
    pdir = user_profiles_dir if user_profiles_dir is not None else profiles_dir(harness)
    result: list[tuple[Profile, str]] = []
    for name in list_profile_names(user_profiles_dir=pdir, harness=harness):
        has_file = (pdir / f"{name}.yaml").is_file()
        in_builtin = name in builtin_profiles(harness)
        source = "override" if (has_file and in_builtin) else ("custom" if has_file else "built-in")
        result.append((load_profile(name, user_profiles_dir=pdir, harness=harness), source))
    return result


def scaffold_profile(
    name: str, *, extends: str = "code", user_profiles_dir: Path | None = None, harness: str = "agy"
) -> Path:
    """Create a starter YAML profile in the user's profiles directory."""
    pdir = user_profiles_dir if user_profiles_dir is not None else profiles_dir(harness)
    validate_name(name)
    validate_name(extends)
    if extends not in builtin_profiles(harness) and not (pdir / f"{extends}.yaml").is_file():
        raise KeyError(f"Base profile {extends!r} does not exist")
    pdir.mkdir(parents=True, exist_ok=True)
    target = pdir / f"{name}.yaml"
    if target.exists():
        raise FileExistsError(f"Profile already exists: {target}")
    template = f"extends: {extends}\ndescription: Custom {harness} profile based on {extends}\n"
    target.write_text(template)
    return target
