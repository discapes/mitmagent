# mitmagy

Run Antigravity CLI, Claude Code, or Codex with a smaller coding prompt and tool catalog. The selected CLI owns sign-in, model selection, permissions, tool execution, history, and the terminal interface.

## Install and run

Requires Python 3.11+, uv, and the signed-in CLI you intend to use.

```sh
uv tool install .
mitmagy                        # original agy invocation
mitmagy claude
mitmagy codex
mitmagy claude -p 'Read the failing test and explain the failure.'
mitmagy codex exec 'Fix the failing parser test.'
mitmagy --bare --system 'Answer in one sentence.' agy -p 'Explain TLS.'
mitmagy --tools Read,Bash --no-mcp claude -p 'Review the changes.'
```

Put wrapper options before the harness name. Everything after the name goes to the native CLI, including its own `--profile`, `--tools`, `--help`, and `--`. Existing agy commands such as `mitmagy -c`, `mitmagy -P review -p hi`, and `mitmagy -- --help` still work.

For drop-in invocation, put symlinks in a dedicated directory ahead of the native binaries on `PATH`. The launcher reads its invoked name, skips its own links, and executes the next matching binary. This setup applies to the current shell.

```sh
mkdir -p ~/.local/share/mitmagy/bin
for cli in agy claude codex; do
    ln -s "$(command -v mitmagy)" "$HOME/.local/share/mitmagy/bin/$cli"
done
export PATH="$HOME/.local/share/mitmagy/bin:$PATH"
claude -p 'Explain this project.'
codex exec 'Run the parser tests.'
```

## Harness behavior

| Harness | How the code profile reduces context |
| --- | --- |
| agy | Rewrites Google Code Assist conversation turns. Retains the coding tools, MCP tools, project rules and skills. Removes orchestration tools, artifact schemas, message wrappers and repeated nudges. See the [sanitized agy diff](docs/prompt-diff.html). |
| Claude Code | Supplies Claude's native system prompt and built-in tool list. The defaults are Bash, Read, Edit, Write, AskUserQuestion, Skill and ToolSearch. Claude constructs the Messages request itself, including its billing header, cache markers, CLAUDE.md, and available MCP tools. The actual catalog depends on the CLI mode and account. Explicit native prompt or tool options take precedence. |
| Codex | Rewrites Responses API requests over WebSocket or HTTP. Replaces the base instructions, filters flat or namespaced tools, and trims the code-mode catalog to the signatures for shell, patching, terminal input and image viewing. Retains project rules, skills, permission instructions, and unrecognized context blocks. Local sessions use the embedded app server so the process that calls the model inherits the proxy. |

Tool filters control the declarations presented to the model. Codex's code-mode runtime can still discover nested tools. Use the harness's permissions and sandbox settings for access control.

### Measured on a file-read task

Each CLI ran a fresh session in the same small workspace with a project rules file and the host's normal skills and MCP configuration. Each used a tool, read the marker from disk, and returned it. The table shows provider-reported input tokens on the first inference, including cached input. Your model, workspace, and installed tools affect the result.

| CLI | Model | Passthrough | Code profile | Reduction |
| --- | --- | ---: | ---: | ---: |
| Claude Code 2.1.332 | Claude Opus 5.5 | 24,483 | 15,902 | 35.0% |
| Codex CLI 0.172.0 | GPT-6.2-Astra | 21,760 | 9,374 | 56.9% |

## Profiles

All three harnesses support `code`, `bare` and `passthrough`. Bare starts in a harness-specific isolated workspace with a minimal prompt and tool catalog. Claude retains its protocol identity and Codex retains runtime permission context. agy and Claude also support `web` for an isolated search session.

```sh
mitmagy profiles --harness claude
mitmagy init review --harness claude
mitmagy -P review claude -p 'Review the pending changes.'
MITMAGY_PROFILE=review claude -p 'Review the pending changes.'   # via symlink
mitmagy --tools Read --no-mcp --show-config claude
```

Profiles live under `~/.config/mitmagy/profiles/` for agy and its `claude/` and `codex/` subdirectories for the other CLIs. Each harness can override its own default with a `code.yaml` that extends `code`. Inheritance and relative system prompt files resolve inside the chosen harness's profile directory.

```yaml
# ~/.config/mitmagy/profiles/claude/review.yaml
extends: code
description: Read-only review
keep_tools: [Read, Grep, Glob]
keep_mcp_tools: false
system_append: Report defects with file paths and line numbers.
```

Common fields include `extends`, `description`, `system_mode` (replace, strip, passthrough), `system_prompt`, `system_file`, `system_append`, `include_rules`, `include_skills`, `keep_tools`, `drop_tools`, `keep_mcp_tools`, `strip_tools`, `isolated`, `notify`, and `harness_args`. Tool names use the native spelling. All prompt templates support `{cwd}` and `{os}` in replace mode. agy also supports `{workspaces}`, `{conversation_id}`, `{session_info}`, `{skills}`, `{skills_section}`, `{rules}`, and `{rules_section}`.

The agy adapter also accepts `agy_args`, `drop_skills`, `drop_builtin_skills`, `unwrap_user_messages`, `strip_system_messages` (none, nudges, all), and `skip_monitors`. Its existing monitor setting is controlled by `--monitors` and `--no-monitors`. Both agy and Codex support `trim_tool_schemas`.

## Inspect a run

```sh
mitmagy stats --harness codex
mitmagy path --harness codex
mitmagy diff --harness codex --open

# Compare Claude's natively generated request with a fresh stock run in the same directory.
mitmagy --passthrough claude -p 'Read sample.txt.'
mitmagy claude -p 'Read sample.txt.'
mitmagy stats --harness claude --against passthrough
mitmagy diff --harness claude --against passthrough --open
```

Request sizes are character counts of serialized JSON. Token counts come from the provider. For incremental protocols, inspection retains the latest request containing the prompt or tool catalog. Usage includes subsequent tool-result inferences. Each run has its own private directory under the XDG cache, so concurrent sessions have separate logs, requests, and totals. `path` resolves the selected profile's current capture. Older agy captures remain readable.

## Architecture and compatibility

The [session launcher](src/mitmagy/session.py) runs a loopback mitmdump, chains an existing HTTPS proxy, supplies the native CA variables, and supervises the proxy and CLI together. Only the selected model hosts are decrypted. [The addon](src/mitmagy/addon.py) handles HTTP and WebSocket events, streaming, captures, and warnings. [Profiles](src/mitmagy/config.py) resolve policy once per invocation. The [harness adapters](src/mitmagy/harnesses) own host and request matching, native launch options, wire-format transformations, inspection views, and token accounting.

Supported inference routes are Google's Code Assist stream, Anthropic's first-party Messages API, and the OpenAI/ChatGPT Responses endpoints. Claude's native launch options also apply when using a different provider, but capture and usage accounting require a supported route. With an explicit Codex `--remote`, the remote app server owns inference and its network configuration.

Codex recognizes base instructions through their protocol metadata, edits the associated metadata arrays together, and preserves incremental response IDs and tool results. It retains the original code-mode description when it cannot recognize the nested signatures. Failed rewrites and missed headless interceptions surface in stderr and the run log. Desktop notifications can be disabled with `--no-notify` or `MITMAGY_NO_NOTIFY=1`.

## Development

```sh
uv tool install --editable .
uv sync
uv run pytest
uv build
```

Use synthetic fixtures or redact captures before committing. Live requests can contain project instructions, file contents, conversation IDs, and account-linked session data.
