# mitmagent

Send up to 94% fewer tokens with every request from Claude Code, Codex, Antigravity and pi, run directly or through T3 Code:

- Claude Code: 38k → 2.4k tokens (94% less)
- Codex: 21k → 1.7k tokens (92% less)
- Antigravity: 9.2k → 1.7k tokens (81% less)

Each CLI sends its full system prompt and tool catalog again on every turn. mitmagent replaces them with a lean coding prompt and the tools you use, so every turn of every session costs less. Your coding tools, project rules, skills and MCP servers keep working, and the CLI still owns sign-in, model selection, permissions, tool execution, history and the terminal interface.

## Install and run

Requires Python 3.11+, uv, and the signed-in CLI you intend to use.

```sh
uv tool install .
mitmagent agy
mitmagent claude
mitmagent codex
mitmagent pi
mitmagent claude -p 'Read the failing test and explain the failure.'
mitmagent codex exec 'Fix the failing parser test.'
mitmagent --bare --system 'Answer in one sentence.' agy -p 'Explain TLS.'
mitmagent --tools Read,Bash --no-mcp claude -p 'Review the changes.'
```

Put wrapper options before the harness name. Everything after the name goes to the native CLI, including its own `--profile`, `--tools`, `--help`, and `--`. Run `mitmagent` alone for help.

For drop-in invocation, put symlinks in a dedicated directory ahead of the native binaries on `PATH`. The launcher reads its invoked name, skips its own links, and executes the next matching binary. This setup applies to the current shell.

```sh
mkdir -p ~/.local/share/mitmagent/bin
for cli in agy claude codex pi; do
    ln -s "$(command -v mitmagent)" "$HOME/.local/share/mitmagent/bin/$cli"
done
export PATH="$HOME/.local/share/mitmagent/bin:$PATH"
claude -p 'Explain this project.'
codex exec 'Run the parser tests.'
```

## Harness behavior

| Harness | How the code profile reduces context |
| --- | --- |
| agy | Rewrites Google Code Assist conversation turns. Retains the coding tools, MCP tools, project rules and user skills. Removes orchestration and question tools, built-in skills, artifact schemas, message wrappers and repeated nudges. The code profile allows six native tools and recognizes the `mcp_` tool namespace. |
| Claude Code | Supplies a concise coding prompt via `--system-prompt`, restricts built-in tools (`Bash`, `Read`, `Edit`, `Write`, `Skill`), trims their schemas (`$schema`, plus Bash's git policy, description examples and sandbox override), drops `Skill` when no skills are listed, disables `claude.ai` cloud connectors (`ENABLE_CLAUDEAI_MCP_SERVERS=false`), and filters built-in/synced skills, boilerplate environment and permission-mode lines, auto-attached user context reminders, and `EndConversation` / `advisor` / `DeferredToolPlaceholder` on the wire while keeping user skills, `CLAUDE.md`, local MCP tools, and the billing header intact. Explicit native prompt or tool options take precedence. |
| Codex | Rewrites Responses API requests over WebSocket or HTTP. Replaces the base instructions with a concise coding prompt, filters flat or namespaced tools, trims the code-mode catalog to shell, patching, terminal input, and image viewing, drops return-field comments from its signatures and `wait` bullets that repeat its parameter descriptions, removes the `request_user_input` question tools, trims `<environment_context>` to `<cwd>` and `<current_date>`, and drops built-in/curated plugin skills, built-in `mcp__codex_apps__*` deferred namespaces, sandbox/escalation instructions, default collaboration-mode boilerplate, and multi-agent blocks when collaboration tools are absent. Retains project rules, user skills, and unrecognized context blocks. Local sessions use the embedded app server so the process that calls the model inherits the proxy. |
| pi | Rewrites Responses API requests from pi's `openai-codex` and `openai` providers. Supplies the concise coding prompt via `--system-prompt`, which keeps pi's project context, skills and working directory, and drops Anthropic skills synced into `~/.agents/skills/synced`. Keeps the tools pi loads, including extension tools. Sets `NODE_USE_ENV_PROXY=1` so pi's HTTP and WebSocket clients use the proxy. |

### T3 Code

T3 Code starts each harness by name from `PATH`, so the drop-in symlinks wrap its sessions too. The `code` and `bare` profiles (`strip_t3`) remove what T3 adds, leaving requests close to the direct CLI's:

- the `t3-code` MCP tools and their deferred-tool listings, and the `tool_search` tool T3 activates in pi
- the orchestration, PR-linking, browser, device, background-wait and send-to-user prompt sections, whether appended to the system prompt (Claude, pi), sent as tagged developer items (Codex) or prepended to the prompt with a `<user_request>` wrapper (agy, pi)
- the image and file metadata in `<t3_context>`; the attachment's path and other context entries stay

Claude Code re-declares a resumed session's original tools whatever `--tools` says, and T3 resumes a thread's session whenever it starts a new Claude process. mitmagent therefore drops built-in tools that are missing from the `--tools` value Claude was launched with, and the deferred-tool list when `ToolSearch` is among them.

T3's `<runtime_info>` note about linking files by absolute path stays, so file references open in T3's viewer. ACP plan mode keeps T3's plan-mode instruction, its only channel to agy. Claude treats T3's `--tools default` as no explicit choice, so the profile's tool list applies. Codex also rewrites T3's title, commit-message and branch-name `codex exec` runs, which T3 marks with its own originator.

Measured on a `hi` turn through T3 Code with personal rules and skills present:

| Harness | Request characters | Tools | Input tokens sent |
| --- | ---: | ---: | ---: |
| Claude Code | 109,193 → 18,136 | 89 → 5 | 5,957 |
| Codex | 116,639 → 20,385 | 14 → 2 | 3,681 |
| agy | 61,040 → 20,286 | 18 → 6 | 5,237 |
| pi | 36,938 → 15,734 | 9 → 5 | 3,313 |

### Checking what is sent

Rewrites edit the places each harness is known to put content. After every rewrite, mitmagent also reads the outgoing request as a whole: tools the profile or Claude's `--tools` excludes, T3 tool names in system text, and T3 prompt markers raise an `unremoved_content` warning with a desktop notification, whichever channel they arrived through. `mitmagent audit [HARNESS...] [-P profile]` replays every saved capture, from all profiles, through the current rewrite and exits with status 1 if any request would still carry such content. Run it after changing a rewrite.

Tool filters control the declarations presented to the model. Codex's code-mode runtime can still discover nested tools. Use the harness's permissions and sandbox settings for access control.

### Request diffs

Run [`scripts/request-diffs`](scripts/request-diffs) with the installed wrapper and three signed-in CLIs to regenerate these files. It drives fresh interactive sessions over a PTY in an empty Git workspace with no custom rules or skills. The script requires Linux and Bubblewrap, which masks personal instruction files and skill directories while leaving built-in/synced catalogs visible. All three CLIs use their normal home, settings, model, and plugin configuration.

The files are the direct output of `mitmagent diff --against passthrough`. Each harness runs a `passthrough` baseline session and a `code` session so all three reports include server-measured input tokens alongside character and tool counts. Both sides use the same fixed stand-ins for all UUIDs and for Claude billing checksums. The injected account email is always `developer@example.org`. Paths, prompt text, and tool definitions are preserved.

| Harness | Input tokens | Request characters | Tools |
| --- | ---: | ---: | ---: |
| [Antigravity](docs/agy-diff.html) | 9,236 → 1,743 (-81.1%) | 40,753 → 8,419 | 15 → 6 |
| [Claude Code](docs/claude-diff.html) | 37,810 → 2,379 (-93.7%) | 117,033 → 14,244 | 15 → 4 |
| [Codex CLI](docs/codex-diff.html) | 20,740 → 1,655 (-92.0%) | 101,587 → 10,457 | 12 → 2 |

`scripts/request-diffs --t3` produces the same reports for sessions started through T3 Code, using a private T3 data directory with the desktop provider settings. Add harness names, such as `--t3 claude codex`, to capture only those.

| Through T3 Code | Input tokens | Tools |
| --- | ---: | ---: |
| [Claude Code](docs/t3-claude-diff.html) | 39,783 → 2,650 (-93.3%) | 17 → 4 |
| [Codex CLI](docs/t3-codex-diff.html) | 20,841 → 1,748 (-91.6%) | 14 → 2 |

## Profiles

All four harnesses support `code`, `bare` and `passthrough`. Bare starts in a harness-specific isolated workspace with a minimal prompt and tool catalog. Claude retains its protocol identity. agy and Claude also support `web` for an isolated search session.

```sh
mitmagent profiles claude
mitmagent init claude review
mitmagent -P review claude -p 'Review the pending changes.'
MITMAGENT_PROFILE=review claude -p 'Review the pending changes.'   # via symlink
mitmagent --tools Read --no-mcp --show-config claude
```

Profiles live under `~/.config/mitmagent/profiles/<harness>/`. Use `mitmagent --show-config <harness>` to export the resolved YAML, including the prompt text and the fields supported by that harness. Each harness can override its own default with a `code.yaml` that extends `code`. Inheritance and relative system prompt files resolve inside the chosen harness's profile directory.

```yaml
# ~/.config/mitmagent/profiles/claude/review.yaml
extends: code
description: Read-only review
keep_tools: [Read, Grep, Glob]
keep_mcp_tools: false
system_append: Report defects with file paths and line numbers.
```

Common fields include `extends`, `description`, `system_mode` (replace, strip, passthrough), `system_prompt`, `system_file`, `system_append`, `include_rules`, `include_skills`, `keep_tools`, `drop_tools`, `keep_mcp_tools`, `strip_tools`, `strip_t3`, `isolated`, `notify`, and `harness_args`. Tool names use the native spelling. All prompt templates support `{cwd}` and `{os}` in replace mode. agy also supports `{workspaces}`, `{conversation_id}`, `{session_info}`, `{skills}`, `{skills_section}`, `{rules}`, and `{rules_section}`.

All four harnesses support `drop_builtin_skills` (`--no-builtin-skills`). The agy adapter also accepts `drop_skills`, `unwrap_user_messages`, `strip_system_messages` (none, nudges, all), and `skip_monitors` (`--monitors` / `--no-monitors`). Claude accepts `keep_claudeai_mcp`, Codex accepts `keep_builtin_apps`, and agy, Claude and Codex support `trim_tool_schemas`.

## Inspect a run

```sh
mitmagent runs --days 7
mitmagent stats codex
mitmagent path codex
mitmagent diff codex --open

# Compare Claude's natively generated request with a fresh stock run in the same directory.
mitmagent --passthrough claude -p 'Read sample.txt.'
mitmagent claude -p 'Read sample.txt.'
mitmagent stats claude --against passthrough
mitmagent diff claude --against passthrough --open
```

Request sizes are character counts of serialized JSON. Token counts come from the provider. For incremental protocols, inspection retains the latest request containing the prompt or tool catalog. Usage includes subsequent tool-result inferences. Each run has its own private directory under `~/.cache/mitmagent/<harness>/<profile>/` (or the XDG cache), so concurrent sessions have separate logs, requests, and totals. A run keeps its working directory and launch options (`run.json`), its latest original and sent request, one line per request and response (`turns.jsonl`) and its warnings. Runs idle for more than 14 days are deleted when another run of the same harness and profile finishes. `path` resolves the selected profile's current capture.

`runs` lists each run with an inference: turns, the largest tool count and prompt-and-tool overhead it sent, its largest input token count, its warnings, and anything its last sent request still contained that the profile removes. Compare the overhead with `passthrough` rows and the request diffs. Runs without model requests, such as version probes, are counted but not listed.

## Architecture and compatibility

The [session launcher](src/mitmagent/session.py) runs a loopback mitmdump, chains an existing HTTPS proxy, supplies the native CA variables, and supervises the proxy and CLI together. Only the selected model hosts are decrypted. [The addon](src/mitmagent/addon.py) handles HTTP and WebSocket events, streaming, captures, and warnings. [Profiles](src/mitmagent/config.py) resolve policy once per invocation. The [harness adapters](src/mitmagent/harnesses) declare their supported profile fields and presets, and own host and request matching, native launch options, wire-format transformations, inspection views, and token accounting.

Supported inference routes are Google's Code Assist stream, Anthropic's first-party Messages API, and the OpenAI/ChatGPT Responses endpoints. pi requests on other providers pass through unchanged. Claude's native launch options also apply when using a different provider, but capture and usage accounting require a supported route. With an explicit Codex `--remote`, the remote app server owns inference and its network configuration.

Codex recognizes base instructions through their protocol metadata, edits the associated metadata arrays together, and preserves incremental response IDs and tool results. It retains the original code-mode description when it cannot recognize the nested signatures. Failed rewrites and missed headless interceptions surface in stderr and the run log. Desktop notifications can be disabled with `--no-notify` or `MITMAGENT_NO_NOTIFY=1`.

mitmagent is intended for use with the harness's bypass-permissions mode. The profiles remove sandbox-related instructions from the prompt.

## Development

```sh
uv tool install --editable .
uv sync
uv run pytest
mitmagent audit
uv build
```

Use synthetic fixtures or redact captures before committing. Live requests can contain project instructions, file contents, conversation IDs, and account-linked session data.
