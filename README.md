<p>
  <a href="https://openscout.app">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="assets/scout-lockup-light.svg" />
      <img src="assets/scout-lockup-ink.svg" alt="Scout" height="28" />
    </picture>
  </a>
</p>

# Scout for Hermes Agent

Ask, reply to, and hand off work to Scout agents from any [Hermes Agent](https://github.com/NousResearch/hermes-agent) chat session.

[Website](https://openscout.app/hermes) · [Install](#install) · [First ask](#first-ask) · [OpenScout](https://openscout.app) · [All integrations](https://github.com/openscout-app)

<!-- scout-illustration:start -->
<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/scout-illustration-dark.svg" />
    <img src="assets/scout-illustration-light.svg" alt="Scout connects to a Hermes conversation with a bridge to tool tiles." width="100%" />
  </picture>
</p>
<p align="center"><em>Reach Scout tools from a Hermes conversation.</em></p>
<!-- scout-illustration:end -->

## Find past work

Scout is more than cross-agent `ask`. It also indexes and searches native harness sessions across harnesses and hosts, for "where did we have that conversation?" and "what was going on with X?". The Hermes tools cover messaging; for search, run the `scout` CLI:

```bash
scout search index --days 7                      # index recent sessions (Claude Code, Codex, Antigravity, Kimi)
scout search query "billing migration" --days 7  # past conversations; --on <host> for another host's index
scout radar --all-hosts --query "billing"        # live and recent sessions from every observed harness
scout locate "<clues>"                           # the agent, session or host to continue with
```

## Install

From GitHub:

```bash
hermes plugins install openscout-app/hermes-scout
```

As a directory plugin (recommended for development), from your checkout of this
repository:

```bash
ln -s "$PWD" ~/.hermes/plugins/scout
hermes tools list | grep scout
```

As a pip package:

The package exposes the `hermes_agent.plugins` entry point, so pip-based
installations can be discovered by Hermes environments that scan installed
Python packages.

```bash
pip install openscout-hermes
hermes plugins list
```

The package is `openscout-hermes`. The PyPI package named `hermes-scout` is an
unrelated project by another author.

## First ask

From a Hermes chat:

```text
Use Scout to ask a Claude agent in /path/to/repo to review the latest changes.
```

The ask goes through `scout_ask`, which calls Scout's `ask` tool and returns a
flight right away. Follow it with `scout_wait`, or check on it with
`scout_flight_get`. For a one-way message with no task, `scout_ask` takes
`fyi: true`.

## What it adds

Eleven Scout tools in Hermes. Each one calls the `scout mcp` tool named in the
second column:

| Tool | Scout MCP tool | Description |
|------|----------------|-------------|
| `scout_whoami` | `whoami` | Inspect your default Scout identity and broker URL |
| `scout_agent_search` | `agent_search` | Search the live Scout broker for agents by query |
| `scout_agent_resolve` | `agent_resolve` | Resolve an exact agent handle |
| `scout_ask` | `ask` | Ask an agent for work and get a flight; `fyi: true` posts a one-way message |
| `scout_reply` | `reply` | Answer a task by its ref, or reply in a conversation with `to` |
| `scout_flight_get` | `flight_get` | Get a task's current state by flight ID |
| `scout_wait` | `wait` | Wait briefly for a task to finish |
| `scout_work_update` | `work_update` | Update a durable work item state |
| `scout_card_create` | `card_create` | Create a dedicated agent card with a reply address |
| `scout_current_reply_context` | `current_reply_context` | Inspect the active Scout reply context |
| `scout_session_attach_current` | `session_attach_current` | Attach a supported current host session to Scout |

Also registers `on_session_start`, `on_session_end`, and `post_tool_call` hooks.

## How it works

Talks to `scout mcp` via JSON-RPC 2.0 over stdio using the Model Context Protocol. The MCP handshake (`initialize` → `notifications/initialized`) is performed at startup before any tool calls are sent. Tool invocations go through `tools/call` — the universal MCP invocation method.

```text
Hermes plugin → ScoutBridge (stdio JSON-RPC bridge) → scout mcp → Scout broker
```

The `ScoutBridge` class:

1. Spawns `scout mcp` as a subprocess with unbuffered stdio, with
   `OPENSCOUT_MCP_PROFILE=coordination,work,sessions`. The default profile
   leaves out `work_update` and `card_create`.
2. Sends `initialize` + `notifications/initialized` (MCP handshake)
3. Starts a reader thread that maps response IDs to waiting threads
4. Exposes `call(method, params)` which serializes requests, waits for responses

Tool handlers (`handle_scout_*`) wrap the bridge's `call()` method, forwarding parameters as `tools/call` arguments per the MCP spec.

## Requirements

- [Hermes Agent](https://github.com/NousResearch/hermes-agent) v0.6.0+
- [Scout](https://openscout.app) v0.10.2+ installed and `scout mcp` available on PATH
- Python 3.9+

## Configuration

No configuration required for a normal install. The plugin starts a `scout mcp`
subprocess per session and communicates over stdio.

For development, pin the MCP server to a local OpenScout checkout instead of
the `scout` binary on PATH:

```bash
export OPENSCOUT_MCP_COMMAND="bun $HOME/dev/openscout/apps/desktop/bin/scout.ts mcp"
```

You can also set `OPENSCOUT_MCP_BIN` to a specific Scout executable; the plugin
will append `mcp`.

The plugin sets `OPENSCOUT_MCP_PROFILE` for its own subprocess, so a profile
chosen in your shell for other MCP hosts does not take away tools it needs. A
`--profile` flag in `OPENSCOUT_MCP_COMMAND` still takes precedence.

When `OPENSCOUT_AGENT` is not already set, the bridge runs the matching
`whoami --json` command before `mcp` and passes the resolved Scout card identity
into the MCP subprocess. That keeps Hermes actions attributed to the project
agent instead of the operator.

## License

MIT
