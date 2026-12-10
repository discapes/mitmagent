"""Profile definitions, built-in presets, XDG paths, and YAML profile loading."""

from __future__ import annotations

import io
import os
import platform
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from types import UnionType
from typing import Any, Literal, get_args, get_origin, get_type_hints

from ruamel.yaml import YAML

from mitmagent.harnesses import protocol

PACKAGE_DIR = Path(__file__).parent

SystemMode = Literal["replace", "strip", "passthrough"]


def cache_dir() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "mitmagent"


def data_dir() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "mitmagent"


def config_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "mitmagent"


def profiles_dir(harness: str) -> Path:
    return config_dir() / "profiles" / harness


def validate_name(name: str) -> str:
    if not isinstance(name, str) or not name or Path(name).name != name or name in (".", ".."):
        raise ValueError(f"Invalid profile name: {name!r}")
    return name


def dump_dir(profile_name: str, harness: str) -> Path:
    return cache_dir() / harness / validate_name(profile_name)


def _matches_type(value: Any, hint: Any) -> bool:
    origin, args = get_origin(hint), get_args(hint)
    if origin is Literal:
        return value in args
    if origin is UnionType:
        return any(_matches_type(value, kind) for kind in args)
    if origin is list:
        return isinstance(value, list) and all(_matches_type(item, args[0]) for item in value)
    return isinstance(value, hint)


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
    keep_tools: list[str] | None = None
    drop_tools: list[str] = field(default_factory=list)
    keep_mcp_tools: bool = True
    strip_tools: bool = False
    strip_t3: bool = False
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
        text = Path(self.system_file).expanduser().read_text() if self.system_file else self.system_prompt or ""
        return text.replace("{cwd}", cwd).replace("{os}", platform.system()).strip()

    def render(self, original: str, cwd: str) -> str:
        text = original if self.system_mode == "passthrough" else self.prompt(cwd)
        return "\n\n".join(filter(None, (text, self.system_append)))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_yaml(self) -> str:
        yaml = YAML()
        yaml.default_flow_style = False
        buf = io.StringIO()
        data = {k: v for k, v in self.to_dict().items() if k != "name" and v is not None}
        if self.system_file:
            data.pop("system_file")
            data["system_prompt"] = Path(self.system_file).expanduser().read_text()
        yaml.dump(data, buf)
        return buf.getvalue()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Profile:
        valid = {f.name for f in fields(cls)}
        unknown = sorted(set(data) - valid)
        if unknown:
            raise ValueError(f"Unknown profile field(s): {', '.join(unknown)}")
        hints = get_type_hints(cls)
        for key, value in data.items():
            if not _matches_type(value, hints[key]):
                raise ValueError(f"Invalid {key}: {value!r}")
        return cls(**data)


def coding_presets(cls: type[Profile], harness: str, tools: tuple[str, ...]) -> dict[str, Profile]:
    code = cls(
        name="code",
        description=f"Lean {harness} coding session with project rules, skills and MCP",
        system_mode="replace",
        system_prompt="You are a coding agent. Inspect the workspace, "
        "implement the user's request, and verify your changes.",
        keep_tools=list(tools),
        strip_t3=True,
    )
    bare = cls(
        name="bare",
        description="Minimal prompt and tools, isolated workspace",
        system_mode="strip",
        include_rules=False,
        include_skills=False,
        strip_tools=True,
        keep_mcp_tools=False,
        strip_t3=True,
        isolated=True,
    )
    return {
        "code": code,
        "bare": bare,
        "passthrough": cls(name="passthrough", description="Capture native requests"),
    }


def _read_yaml(path: Path) -> dict[str, Any]:
    yaml = YAML(typ="safe")
    raw = yaml.load(path.read_text())
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"Profile {path} must be a YAML mapping")
    return raw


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
    harness: str,
    _stack: tuple[str, ...] = (),
    _builtin_only: bool = False,
) -> Profile:
    """Load a built-in or user YAML profile, resolving `extends` inheritance."""
    validate_name(name)
    adapter = protocol(harness)
    presets = adapter.BUILTIN_PROFILES
    if not _builtin_only and name in _stack:
        chain = " -> ".join([*_stack, name])
        raise ValueError(f"Cyclic profile inheritance: {chain}")

    pdir = user_profiles_dir if user_profiles_dir is not None else profiles_dir(harness)
    yaml_path = pdir / f"{name}.yaml"

    if not _builtin_only and yaml_path.is_file():
        raw = _read_yaml(yaml_path)
        allowed = {f.name for f in fields(adapter.Profile)} - {"name"} | {"extends"}
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise ValueError(f"Unknown key(s) in {yaml_path}: {', '.join(unknown)}")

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
            merged = adapter.Profile(name=name).to_dict()

        if "system_file" in raw:
            raw["system_file"] = _resolve_system_file(raw["system_file"], yaml_path.parent)
            raw.setdefault("system_prompt", None)
        if "system_prompt" in raw and raw["system_prompt"] is not None:
            raw.setdefault("system_file", None)

        merged.update(raw)
        merged["name"] = name
        return adapter.Profile.from_dict(merged)

    if name in presets:
        return adapter.Profile.from_dict(presets[name].to_dict())

    available = ", ".join(list_profile_names(user_profiles_dir=pdir, harness=harness))
    raise KeyError(f"Unknown profile {name!r}. Available profiles: {available}")


def list_profile_names(*, user_profiles_dir: Path | None = None, harness: str) -> list[str]:
    pdir = user_profiles_dir if user_profiles_dir is not None else profiles_dir(harness)
    names = list(protocol(harness).BUILTIN_PROFILES)
    if pdir.is_dir():
        for p in sorted(pdir.glob("*.yaml")):
            if p.stem not in names:
                names.append(p.stem)
    return names


def list_profiles(*, user_profiles_dir: Path | None = None, harness: str) -> list[tuple[Profile, str]]:
    """Return `(profile, source)` pairs where source is 'built-in', 'override', or 'custom'."""
    pdir = user_profiles_dir if user_profiles_dir is not None else profiles_dir(harness)
    result: list[tuple[Profile, str]] = []
    for name in list_profile_names(user_profiles_dir=pdir, harness=harness):
        has_file = (pdir / f"{name}.yaml").is_file()
        in_builtin = name in protocol(harness).BUILTIN_PROFILES
        source = "override" if (has_file and in_builtin) else ("custom" if has_file else "built-in")
        result.append((load_profile(name, user_profiles_dir=pdir, harness=harness), source))
    return result


def scaffold_profile(
    name: str, *, extends: str = "code", user_profiles_dir: Path | None = None, harness: str
) -> Path:
    """Create a starter YAML profile in the user's profiles directory."""
    pdir = user_profiles_dir if user_profiles_dir is not None else profiles_dir(harness)
    validate_name(name)
    validate_name(extends)
    if extends not in protocol(harness).BUILTIN_PROFILES and not (pdir / f"{extends}.yaml").is_file():
        raise KeyError(f"Base profile {extends!r} does not exist")
    pdir.mkdir(parents=True, exist_ok=True)
    target = pdir / f"{name}.yaml"
    if target.exists():
        raise FileExistsError(f"Profile already exists: {target}")
    template = f"extends: {extends}\ndescription: Custom {harness} profile based on {extends}\n"
    target.write_text(template)
    return target
