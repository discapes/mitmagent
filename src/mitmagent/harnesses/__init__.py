"""Wire protocols supported by the session launcher and mitmproxy addon."""

from dataclasses import dataclass
from importlib import import_module

HARNESSES = ("agy", "claude", "codex", "pi")


@dataclass
class RequestView:
    system: str
    tools: dict[str, dict]
    messages: list
    user_text: str


def protocol(name: str):
    if name not in HARNESSES:
        raise ValueError(f"Unknown harness: {name}")
    return import_module(f"{__name__}.{name}")
