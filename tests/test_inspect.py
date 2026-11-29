from __future__ import annotations

import json
from pathlib import Path

from mitmagy.config import BUILTIN_PROFILES
from mitmagy.inspect import format_stats, render_diff_html
from mitmagy.harnesses.agy import rewrite_request


def _sample_body() -> dict:
    return {
        "model": "gemini-4-neon-medium",
        "requestType": "agent",
        "request": {
            "contents": [{"role": "user", "parts": [{"text": "<USER_REQUEST>\nhi\n</USER_REQUEST>"}]}],
            "systemInstruction": {
                "parts": [
                    {
                        "text": (
                            "<identity>Antigravity</identity>\n<artifacts>Long artifact block.</artifacts>\n"
                            "<user_information>\nCommand Working Directory: /work/repo\n</user_information>"
                        )
                    }
                ]
            },
            "tools": [
                {
                    "functionDeclarations": [
                        {"name": "read_file", "description": "Read a file.", "parameters": {"type": "OBJECT", "properties": {}}},
                        {
                            "name": "write_file",
                            "description": (
                                "Create a new file. When creating an artifact, always provide ArtifactMetadata. "
                                "When creating non-artifact files, do not provide it."
                            ),
                            "parameters": {
                                "type": "OBJECT",
                                "properties": {"Path": {"type": "STRING"}, "ArtifactMetadata": {"type": "OBJECT"}},
                            },
                        },
                        {"name": "swarm", "description": "Swarm.", "parameters": {"type": "OBJECT", "properties": {}}},
                    ]
                }
            ],
            "labels": {"cascade_id": "conv-1"},
        },
    }


def test_stats_and_html_diff_render(tmp_path: Path):
    orig = _sample_body()
    sent = rewrite_request(orig, BUILTIN_PROFILES["code"], cwd="/work/repo")
    (tmp_path / "original_request.json").write_text(json.dumps(orig))
    (tmp_path / "request.json").write_text(json.dumps(sent))
    (tmp_path / "usage.json").write_text(
        json.dumps({"promptTokenCount": 3200, "cachedContentTokenCount": 1800, "candidatesTokenCount": 42})
    )
    (tmp_path / "session.json").write_text(
        json.dumps({"turns": 4, "promptTokenCount": 14000, "cachedContentTokenCount": 9800, "candidatesTokenCount": 510})
    )

    stats = format_stats("code", base_dump=tmp_path)
    assert "Profile: code" in stats
    assert "Dropped tools" in stats
    assert "swarm" in stats
    assert "3,200" in stats
    assert "Session (4 turns)" in stats
    assert "70%" in stats

    doc = render_diff_html("code", base_dump=tmp_path)
    assert "<!doctype html>" in doc
    assert "mitmagy: code" in doc
    assert "write_file" in doc
    assert "trimmed" in doc
    assert "dropped" in doc
    assert "<h2>User messages</h2>" in doc
    assert doc.index("write_file") < doc.index("read_file") < doc.index("swarm")

    (tmp_path / "warnings.json").write_text(
        json.dumps([{"severity": "warning", "title": "Unwrap failed", "detail": "extra tag", "count": 2}])
    )
    stats_with_warn = format_stats("code", base_dump=tmp_path)
    assert "Warnings (1):" in stats_with_warn
    assert "[WARNING] Unwrap failed (x2): extra tag" in stats_with_warn
