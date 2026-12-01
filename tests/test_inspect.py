from __future__ import annotations

import json
from pathlib import Path

from mitmagent.harnesses.agy import BUILTIN_PROFILES
from mitmagent.inspect import format_stats, render_diff_html
from mitmagent.harnesses.agy import rewrite_request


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
                        {
                            "name": "read_file",
                            "description": "Read a file.",
                            "parameters": {"type": "OBJECT", "properties": {}},
                        },
                        {
                            "name": "write_file",
                            "description": (
                                "Create a new file. When creating an artifact, always provide ArtifactMetadata. "
                                "When creating non-artifact files, do not provide it."
                            ),
                            "parameters": {
                                "type": "OBJECT",
                                "properties": {
                                    "Path": {"type": "STRING"},
                                    "ArtifactMetadata": {"type": "OBJECT"},
                                },
                            },
                        },
                        {
                            "name": "swarm",
                            "description": "Swarm.",
                            "parameters": {"type": "OBJECT", "properties": {}},
                        },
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
        json.dumps(
            {
                "turns": 4,
                "promptTokenCount": 14000,
                "cachedContentTokenCount": 9800,
                "candidatesTokenCount": 510,
            }
        )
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
    assert "Antigravity:" in doc
    assert "write_file" in doc
    assert "Changed" in doc
    assert "Removed" in doc
    assert "<h2>User messages</h2>" in doc
    assert doc.index("write_file") < doc.index("read_file") < doc.index("swarm")

    (tmp_path / "warnings.json").write_text(
        json.dumps([{"severity": "warning", "title": "Unwrap failed", "detail": "extra tag", "count": 2}])
    )
    stats_with_warn = format_stats("code", base_dump=tmp_path)
    assert "Warnings (1):" in stats_with_warn
    assert "[WARNING] Unwrap failed (x2): extra tag" in stats_with_warn


def test_html_diff_headline_shows_token_and_monthly_savings(tmp_path: Path):
    base = tmp_path / "baseline"
    cur = tmp_path / "code"
    base.mkdir()
    cur.mkdir()
    orig = _sample_body()
    sent = rewrite_request(orig, BUILTIN_PROFILES["code"], cwd="/work/repo")
    (base / "request.json").write_text(json.dumps(orig))
    (base / "usage.json").write_text(json.dumps({"promptTokenCount": 37807}))
    (cur / "request.json").write_text(json.dumps(sent))
    (cur / "usage.json").write_text(json.dumps({"promptTokenCount": 5652}))

    doc = render_diff_html("code", base_dump=cur, baseline=base)
    assert "Antigravity: 37.8k &rarr; 5.7k tokens" in doc
    assert "-85%" in doc
    assert "Saves 28.9M tokens a month at 30 conversations a day" in doc
    assert "Compared with a separate baseline session" not in doc


def test_report_measures_and_displays_the_same_complete_codex_prompt(tmp_path):
    source_id = "0193901c-2345-7123-8123-123456789abc"
    old_prompt = f"Base instructions for {source_id}\nSecond paragraph.\nLast paragraph."
    new_prompt = f"Lean instructions for {source_id}"
    for file, prompt in [("original_request.json", old_prompt), ("request.json", new_prompt)]:
        (tmp_path / file).write_text(json.dumps({"instructions": prompt, "input": []}))

    doc = render_diff_html("code", base_dump=tmp_path)
    assert doc == render_diff_html("code", base_dump=tmp_path)
    assert f"{len(old_prompt):,} &rarr; {len(new_prompt):,}" in doc
    assert "Second paragraph.\nLast paragraph." in doc
    assert source_id not in doc
    assert doc.count("dbf6c038-4ae2-415d-8c53-861a57ed235b") == 2


def test_report_substitutes_only_the_injected_account_email(tmp_path):
    for name, email in [
        ("original_request.json", "alice@personal.example"),
        ("request.json", "bob@another.example"),
    ]:
        message = f"The user's email address is {email}. Contact help@example.net."
        (tmp_path / name).write_text(json.dumps({"messages": [{"role": "user", "content": message}]}))
    doc = render_diff_html("code", base_dump=tmp_path)
    assert "alice@personal.example" not in doc and "bob@another.example" not in doc
    assert doc.count("developer@example.org. Contact help@example.net.") == 1


def test_independent_claude_sessions_show_one_unchanged_billing_header(tmp_path):
    for filename, checksum, prompt_id, instructions in [
        ("original_request.json", "3540a", "dc54bafd-9273-499b-a5df-2ac47bf4ef7d", "Native prompt"),
        ("request.json", "1682c", "a5f9ebb2-e1a8-4a1f-97b2-842f3e284a3c", "Lean prompt"),
    ]:
        header = f"x-anthropic-billing-header: cc_version=2.1; cch={checksum}; cc_prompt_id={prompt_id};"
        payload = {"system": [{"text": header}, {"text": instructions}], "messages": []}
        (tmp_path / filename).write_text(json.dumps(payload))
    doc = render_diff_html("code", base_dump=tmp_path)
    assert doc.count("x-anthropic-billing-header:") == 1
    assert '<pre class="diff equal"><span>x-anthropic-billing-header:' in doc
    assert "Native prompt" in doc and "Lean prompt" in doc
