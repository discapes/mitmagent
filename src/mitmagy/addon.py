"""Single mitmproxy addon driven by a serialized mitmagy Profile."""

from __future__ import annotations

import gzip
import json
import os
import sys
import zlib
from pathlib import Path
from typing import Any

from mitmproxy import http

from mitmagy.config import Profile
from mitmagy.rewrite import CHAT_TYPES, rewrite_request

DUMP = Path(os.environ["MITMAGY_DUMP"])
CWD = os.environ.get("MITMAGY_CWD", str(Path.cwd()))
PROFILE = Profile.from_dict(json.loads(os.environ["MITMAGY_CONFIG"]))

_SESSION_STATS: dict[str, int] = {
    "turns": 0,
    "promptTokenCount": 0,
    "cachedContentTokenCount": 0,
    "candidatesTokenCount": 0,
    "thoughtsTokenCount": 0,
    "totalTokenCount": 0,
}


def _atomic_write_json(path: Path, data: Any) -> None:
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    tmp.replace(path)


def _decompress(raw: bytes, encoding: str) -> bytes:
    enc = encoding.lower().strip()
    if enc == "gzip":
        return gzip.decompress(raw)
    if enc == "deflate":
        return zlib.decompress(raw)
    return raw


def _extract_last_usage(raw: bytes, encoding: str) -> dict[str, Any] | None:
    text = _decompress(raw, encoding).decode("utf-8", errors="replace")
    last_usage = None
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        event = json.loads(payload)
        usage = event.get("response", {}).get("usageMetadata")
        if isinstance(usage, dict):
            last_usage = usage
    return last_usage


def request(flow: http.HTTPFlow) -> None:
    if "streamGenerateContent" not in flow.request.path or not flow.request.content:
        return
    try:
        body = json.loads(flow.request.content)
    except ValueError:
        return
    if body.get("requestType") not in CHAT_TYPES:
        return

    flow.metadata["mitmagy"] = True
    _atomic_write_json(DUMP / "original_request.json", body)

    rewritten = rewrite_request(body, PROFILE, cwd=CWD)
    if rewritten != body:
        flow.request.content = json.dumps(rewritten).encode("utf-8")
    _atomic_write_json(DUMP / "request.json", rewritten)


def responseheaders(flow: http.HTTPFlow) -> None:
    # Stream responses immediately so agy renders output live instead of buffering.
    if not flow.metadata.get("mitmagy") or flow.response is None:
        return
    encoding = flow.response.headers.get("content-encoding", "")
    buf = bytearray()

    def tap(chunk: bytes) -> bytes:
        buf.extend(chunk)
        if not chunk:
            try:
                usage = _extract_last_usage(bytes(buf), encoding)
                if usage:
                    _atomic_write_json(DUMP / "usage.json", usage)
                    _SESSION_STATS["turns"] += 1
                    for key in (
                        "promptTokenCount",
                        "cachedContentTokenCount",
                        "candidatesTokenCount",
                        "thoughtsTokenCount",
                        "totalTokenCount",
                    ):
                        _SESSION_STATS[key] += int(usage.get(key, 0))
                    _atomic_write_json(DUMP / "session.json", _SESSION_STATS)
            except Exception as exc:
                print(f"[mitmagy] usage parse error: {exc}", file=sys.stderr)
        return chunk

    flow.response.stream = tap
