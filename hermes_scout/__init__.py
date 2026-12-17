"""
Scout plugin for Hermes — integrates Scout messaging via `scout mcp` stdio MCP server.

Architecture:
  Hermes plugin → ScoutBridge (subprocess bridge to `scout mcp`) → Scout MCP server → Scout broker

The ScoutBridge speaks JSON-RPC 2.0 over stdio using the Model Context Protocol.
MCP requires a handshake (initialize → notifications/initialized) before any tool calls.
Tool invocations use the `tools/call` method, not direct tool-name method calls.

The plugin calls Scout's canonical MCP tool names (`ask`, `reply`, `wait`,
`flight_get`, ...) and starts `scout mcp` with the profile that serves all of
them, SCOUT_MCP_PROFILE.
"""

import json
import os
import shlex
import subprocess
import threading
import uuid
from typing import Any, Optional

# ---------------------------------------------------------------------------
# Subprocess bridge to `scout mcp`
# ---------------------------------------------------------------------------

class ScoutBridge:
    """Speaks JSON-RPC 2.0 over stdio to the Scout MCP server.

    MCP enforces sequential request/response — each call waits for its response
    before sending the next request on this connection.
    """

    def __init__(self):
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self._pending: dict[str, threading.Event] = {}
        self._responses: dict[str, dict] = {}
        self._reader_thread: Optional[threading.Thread] = None

    def start(self) -> None:
        """Start the subprocess, perform MCP handshake, then start the reader."""
        command = _scout_mcp_command()
        env = _with_profile(_scout_mcp_env(command))
        self._proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            bufsize=0,  # unbuffered for stdio
        )

        # MCP requires initialize before any tool calls
        init_resp = self._call_raw("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "hermes-scout-plugin", "version": "1.0"},
        })
        if init_resp.get("error"):
            raise RuntimeError(f"Scout MCP initialize failed: {init_resp['error']}")

        # Tell server we're done with handshake (required by MCP spec)
        self._proc.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized","params":{}}\n')
        self._proc.stdin.flush()

        # NOW start the reader thread — handshake is done, no more races
        self._reader_thread = threading.Thread(target=self._read_loop, daemon=True)
        self._reader_thread.start()

    def close(self) -> None:
        if self._proc:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._proc.kill()
            self._proc = None

    def call(self, method: str, params: Optional[dict] = None, timeout: float = 60) -> Any:
        """Call a Scout MCP method and return its result; raise on a JSON-RPC error."""
        if not self._proc:
            raise RuntimeError("ScoutBridge not started")

        id_ = str(uuid.uuid4())
        request = {"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}

        event = threading.Event()
        with self._lock:
            self._pending[id_] = event

        try:
            raw = json.dumps(request) + "\n"
            self._proc.stdin.write(raw.encode("utf-8"))
            self._proc.stdin.flush()
            event.wait(timeout=timeout)
            with self._lock:
                resp = self._responses.pop(id_, None)
            if resp is None:
                raise TimeoutError(f"Scout MCP call '{method}' timed out")
            if "error" in resp:
                error = resp["error"] or {}
                message = error.get("message") if isinstance(error, dict) else str(error)
                raise RuntimeError(f"Scout MCP call '{method}' failed: {message or error}")
            return resp.get("result")
        finally:
            with self._lock:
                self._pending.pop(id_, None)

    def _call_raw(self, method: str, params: Optional[dict] = None) -> dict:
        """Send a JSON-RPC request and read the matching response by ID.

        Used for the initial handshake (initialize, initialized) where the
        normal pending-map flow is not yet set up.
        """
        if not self._proc:
            raise RuntimeError("ScoutBridge not started")
        id_ = str(uuid.uuid4())
        request = {"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}
        raw = json.dumps(request) + "\n"
        self._proc.stdin.write(raw.encode("utf-8"))
        self._proc.stdin.flush()
        # Read until we get the response with matching id (ignore server notifications)
        while True:
            line = self._proc.stdout.readline()
            if not line:
                raise RuntimeError("Scout MCP closed during handshake")
            msg = json.loads(line.decode("utf-8"))
            if msg.get("id") == id_:
                return msg

    def _read_loop(self) -> None:
        """Read JSON-RPC responses from stdout, unblock waiters by ID."""
        for line in self._proc.stdout:  # type: ignore
            if not line.strip():
                continue
            msg = json.loads(line.decode("utf-8"))
            # Server notifications have no `id` — skip them
            id_ = msg.get("id")
            if id_:
                with self._lock:
                    if id_ in self._pending:
                        self._responses[id_] = msg
                        self._pending[id_].set()


# ---------------------------------------------------------------------------
# Singleton
# ---------------------------------------------------------------------------

_bridge: Optional[ScoutBridge] = None

# The `scout mcp` profile the plugin starts: coordination tools (whoami,
# agent_search, agent_resolve, ask, reply, wait, flight_get,
# current_reply_context, session_attach_current) plus the work group
# (work_update) and the sessions group (card_create). The default profile
# leaves out work_update and card_create. A --profile flag in
# OPENSCOUT_MCP_COMMAND still wins over this.
SCOUT_MCP_PROFILE = "coordination,work,sessions"

# Extra seconds the bridge waits beyond a tool's own wait budget.
_CALL_MARGIN_SECONDS = 15


def _scout_mcp_command() -> list[str]:
    """Resolve the Scout MCP command, allowing dev checkouts to be pinned."""
    explicit = os.environ.get("OPENSCOUT_MCP_COMMAND")
    if explicit:
        return shlex.split(explicit)

    binary = os.environ.get("OPENSCOUT_MCP_BIN")
    if binary:
        return [*shlex.split(binary), "mcp"]

    return ["scout", "mcp"]


def _scout_mcp_env(command: list[str]) -> dict[str, str]:
    """Prepare env for Scout MCP, preserving the project agent identity."""
    env = os.environ.copy()
    if env.get("OPENSCOUT_AGENT", "").strip():
        return env

    whoami_command = _whoami_command_for_mcp(command)
    if not whoami_command:
        return env

    try:
        result = subprocess.run(
            whoami_command,
            capture_output=True,
            text=True,
            timeout=5,
            env=env,
        )
        if result.returncode != 0:
            return env
        payload = json.loads(result.stdout)
        sender_id = str(payload.get("defaultSenderId") or "").strip()
        if sender_id and sender_id != "operator":
            env["OPENSCOUT_AGENT"] = sender_id
    except Exception:
        pass
    return env


def _with_profile(env: dict[str, str]) -> dict[str, str]:
    """Serve every tool the plugin calls, whatever profile the shell selects."""
    env = dict(env)
    env["OPENSCOUT_MCP_PROFILE"] = SCOUT_MCP_PROFILE
    return env


def _whoami_command_for_mcp(command: list[str]) -> Optional[list[str]]:
    try:
        mcp_index = command.index("mcp")
    except ValueError:
        return None
    return [*command[:mcp_index], "whoami", "--json", *command[mcp_index + 1:]]


def _get_bridge() -> ScoutBridge:
    global _bridge
    if _bridge is None:
        _bridge = ScoutBridge()
        _bridge.start()
    return _bridge


def _close_bridge() -> None:
    global _bridge
    if _bridge is not None:
        _bridge.close()
        _bridge = None


def _mcp_result_to_str(result: Any) -> str:
    """Convert an MCP tool result to a plain string; raise RuntimeError on isError."""
    if isinstance(result, dict):
        if result.get("isError"):
            content = result.get("content", [])
            msg = " ".join(b.get("text", "") for b in content if b.get("type") == "text")
            raise RuntimeError(msg or "Scout MCP tool returned an error")
        content = result.get("content", [])
        if content:
            texts = [b.get("text", "") for b in content if b.get("type") == "text"]
            if texts:
                return "\n".join(texts)
        return json.dumps(result)
    if isinstance(result, str):
        return result
    return json.dumps(result)


def _include_optional(args: dict[str, Any], **values: Any) -> dict[str, Any]:
    """Add non-empty optional values to an MCP arguments object."""
    for key, value in values.items():
        if value is not None and value != "":
            args[key] = value
    return args


# ---------------------------------------------------------------------------
# Tool schemas — a subset of each `scout mcp` tool's inputSchema (tools/list)
# ---------------------------------------------------------------------------

SCHEMAS = {
    "scout_whoami": {
        "name": "scout_whoami",
        "description": "Inspect the default Scout sender identity and broker URL for a "
        "working directory. Use when host or workspace context is unclear.",
        "parameters": {
            "type": "object",
            "properties": {
                "currentDirectory": {"type": "string"},
            },
        },
    },
    "scout_agent_search": {
        "name": "scout_agent_search",
        "description": "Search the live Scout broker and discovered agent inventory "
        "for routing candidates.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "currentDirectory": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            },
            "required": ["query"],
        },
    },
    "scout_agent_resolve": {
        "name": "scout_agent_resolve",
        "description": "Resolve one exact Scout agent handle or return ambiguity details.",
        "parameters": {
            "type": "object",
            "properties": {
                "label": {"type": "string", "minLength": 1},
                "currentDirectory": {"type": "string"},
            },
            "required": ["label"],
        },
    },
    "scout_ask": {
        "name": "scout_ask",
        "description": "Ask a Scout agent to answer, review, or build something, and get a "
        "flight to follow. Route with `to` (agent handle or launch profile) or with "
        "`projectPath` (and `harness` when it matters). Set `fyi` to post a one-way "
        "message with no task; `channel` posts an FYI to a channel. "
        "replyMode='notify' (default) returns ids at once; replyMode='inline' waits "
        "up to timeoutSeconds (max 90). Follow a flight with scout_wait or scout_flight_get.",
        "parameters": {
            "type": "object",
            "properties": {
                "body": {"type": "string", "minLength": 1},
                "to": {"type": "string", "minLength": 1},
                "projectPath": {"type": "string", "minLength": 1},
                "harness": {"type": "string"},
                "channel": {"type": "string"},
                "fyi": {"type": "boolean"},
                "replyMode": {"type": "string", "enum": ["none", "inline", "notify"]},
                "timeoutSeconds": {"type": "integer", "minimum": 1, "maximum": 90},
                "currentDirectory": {"type": "string"},
            },
            "required": ["body"],
        },
    },
    "scout_reply": {
        "name": "scout_reply",
        "description": "Answer a Scout task by its ref: a final answer by default, "
        "progress=true for an update that keeps it open, failed=true to close it failed. "
        "Use `to` instead of `ref` for a plain conversation reply.",
        "parameters": {
            "type": "object",
            "properties": {
                "body": {"type": "string", "minLength": 1},
                "ref": {"type": "string", "minLength": 1},
                "to": {"type": "string", "minLength": 1},
                "progress": {"type": "boolean"},
                "failed": {"type": "boolean"},
                "currentDirectory": {"type": "string"},
            },
            "required": ["body"],
        },
    },
    "scout_flight_get": {
        "name": "scout_flight_get",
        "description": "Get the current state or result of a Scout task by its flight ID.",
        "parameters": {
            "type": "object",
            "properties": {
                "flightId": {"type": "string"},
                "currentDirectory": {"type": "string"},
            },
            "required": ["flightId"],
        },
    },
    "scout_wait": {
        "name": "scout_wait",
        "description": "Wait briefly for a Scout task to finish and return its latest state. "
        "When the budget runs out the task keeps going; wait again or check scout_flight_get.",
        "parameters": {
            "type": "object",
            "properties": {
                "flightId": {"type": "string"},
                "timeoutSeconds": {"type": "integer", "minimum": 1, "maximum": 300},
                "currentDirectory": {"type": "string"},
            },
            "required": ["flightId"],
        },
    },
    "scout_work_update": {
        "name": "scout_work_update",
        "description": "Update a durable Scout work item state "
        "(open → working → waiting → review → done → cancelled).",
        "parameters": {
            "type": "object",
            "properties": {
                "workId": {"type": "string"},
                "state": {"type": "string", "enum": ["open", "working", "waiting", "review", "done", "cancelled"]},
                "title": {"type": "string"},
                "summary": {"type": "string"},
                "currentDirectory": {"type": "string"},
            },
            "required": ["workId"],
        },
    },
    "scout_card_create": {
        "name": "scout_card_create",
        "description": "Create a dedicated Scout agent card with a reply-ready return address.",
        "parameters": {
            "type": "object",
            "properties": {
                "currentDirectory": {"type": "string"},
                "agentName": {"type": "string"},
                "displayName": {"type": "string"},
                "harness": {"type": "string", "enum": ["claude", "codex"]},
                "model": {"type": "string"},
            },
        },
    },
    "scout_current_reply_context": {
        "name": "scout_current_reply_context",
        "description": "Inspect whether this MCP host has an active Scout broker reply context.",
        "parameters": {
            "type": "object",
            "properties": {},
        },
    },
    "scout_session_attach_current": {
        "name": "scout_session_attach_current",
        "description": "Attach the current agent session to the Scout broker conversation.",
        "parameters": {
            "type": "object",
            "properties": {
                "currentDirectory": {"type": "string"},
                "projectPath": {"type": "string"},
                "agentId": {"type": "string"},
                "alias": {"type": "string"},
                "displayName": {"type": "string"},
            },
        },
    },
}


# ---------------------------------------------------------------------------
# Tool handlers — all use tools/call
# ---------------------------------------------------------------------------

def _call_tool(name: str, args: dict[str, Any], timeout: float = 60) -> str:
    result = _get_bridge().call("tools/call", {"name": name, "arguments": args}, timeout=timeout)
    return _mcp_result_to_str(result)


def handle_scout_whoami(params: dict, **kwargs) -> str:
    return _call_tool("whoami", _include_optional({}, currentDirectory=params.get("currentDirectory")))


def handle_scout_agent_search(params: dict, **kwargs) -> str:
    args = _include_optional(
        {"query": params.get("query", ""), "limit": params.get("limit", 20)},
        currentDirectory=params.get("currentDirectory"),
    )
    return _call_tool("agent_search", args)


def handle_scout_agent_resolve(params: dict, **kwargs) -> str:
    args = _include_optional(
        {"label": params.get("label", "")},
        currentDirectory=params.get("currentDirectory"),
    )
    return _call_tool("agent_resolve", args)


def handle_scout_ask(params: dict, **kwargs) -> str:
    fyi = bool(params.get("fyi"))
    args: dict[str, Any] = _include_optional(
        {"body": params.get("body", "")},
        to=params.get("to"),
        projectPath=params.get("projectPath"),
        harness=params.get("harness"),
        channel=params.get("channel"),
        currentDirectory=params.get("currentDirectory"),
    )
    timeout: float = 60
    if fyi:
        args["fyi"] = True
    else:
        _include_optional(args, replyMode=params.get("replyMode"))
        if args.get("replyMode") == "inline":
            budget = params.get("timeoutSeconds")
            if budget:
                args["timeoutSeconds"] = budget
            timeout = (budget or 30) + _CALL_MARGIN_SECONDS
    return _call_tool("ask", args, timeout=timeout)


def handle_scout_reply(params: dict, **kwargs) -> str:
    args: dict[str, Any] = _include_optional(
        {"body": params.get("body", "")},
        ref=params.get("ref"),
        to=params.get("to"),
        currentDirectory=params.get("currentDirectory"),
    )
    if params.get("progress"):
        args["progress"] = True
    if params.get("failed"):
        args["failed"] = True
    return _call_tool("reply", args)


def handle_scout_flight_get(params: dict, **kwargs) -> str:
    args = _include_optional(
        {"flightId": params.get("flightId", "")},
        currentDirectory=params.get("currentDirectory"),
    )
    return _call_tool("flight_get", args)


def handle_scout_wait(params: dict, **kwargs) -> str:
    budget = params.get("timeoutSeconds")
    args = _include_optional(
        {"flightId": params.get("flightId", "")},
        timeoutSeconds=budget,
        currentDirectory=params.get("currentDirectory"),
    )
    return _call_tool("wait", args, timeout=(budget or 30) + _CALL_MARGIN_SECONDS)


def handle_scout_work_update(params: dict, **kwargs) -> str:
    work = _include_optional(
        {"workId": params.get("workId", "")},
        state=params.get("state"),
        title=params.get("title"),
        summary=params.get("summary"),
    )
    args = _include_optional({"work": work}, currentDirectory=params.get("currentDirectory"))
    return _call_tool("work_update", args)


def handle_scout_card_create(params: dict, **kwargs) -> str:
    args = _include_optional(
        {},
        currentDirectory=params.get("currentDirectory"),
        agentName=params.get("agentName"),
        displayName=params.get("displayName"),
        harness=params.get("harness"),
        model=params.get("model"),
    )
    return _call_tool("card_create", args)


def handle_scout_current_reply_context(params: dict, **kwargs) -> str:
    return _call_tool("current_reply_context", {})


def handle_scout_session_attach_current(params: dict, **kwargs) -> str:
    args = _include_optional(
        {},
        currentDirectory=params.get("currentDirectory"),
        projectPath=params.get("projectPath"),
        agentId=params.get("agentId"),
        alias=params.get("alias"),
        displayName=params.get("displayName"),
    )
    return _call_tool("session_attach_current", args)


# ---------------------------------------------------------------------------
# Hooks
# ---------------------------------------------------------------------------

def on_session_start(session_id: str, **kwargs) -> None:
    try:
        identity = _get_bridge().call("tools/call", {
            "name": "whoami",
            "arguments": {},
        })
        print(f"[scout] session started — identity: {identity}")
    except Exception as e:
        print(f"[scout] whoami failed: {e}")


def on_session_end(session_id: str, **kwargs) -> None:
    _close_bridge()
    print("[scout] session ended")


def post_tool_call(tool_name: str, params: dict, result: Any, **kwargs) -> None:
    if tool_name.startswith("scout_"):
        print(f"[scout] tool: {tool_name}")


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

def register(ctx):
    """Register all Scout tools, hooks, and slash commands with Hermes."""

    tools = [
        ("scout_whoami", SCHEMAS["scout_whoami"], handle_scout_whoami),
        ("scout_agent_search", SCHEMAS["scout_agent_search"], handle_scout_agent_search),
        ("scout_agent_resolve", SCHEMAS["scout_agent_resolve"], handle_scout_agent_resolve),
        ("scout_ask", SCHEMAS["scout_ask"], handle_scout_ask),
        ("scout_reply", SCHEMAS["scout_reply"], handle_scout_reply),
        ("scout_flight_get", SCHEMAS["scout_flight_get"], handle_scout_flight_get),
        ("scout_wait", SCHEMAS["scout_wait"], handle_scout_wait),
        ("scout_work_update", SCHEMAS["scout_work_update"], handle_scout_work_update),
        ("scout_card_create", SCHEMAS["scout_card_create"], handle_scout_card_create),
        ("scout_current_reply_context", SCHEMAS["scout_current_reply_context"], handle_scout_current_reply_context),
        ("scout_session_attach_current", SCHEMAS["scout_session_attach_current"], handle_scout_session_attach_current),
    ]

    for name, schema, handler in tools:
        ctx.register_tool(
            name=name,
            toolset="scout",
            schema=schema,
            handler=handler,
            description=schema["description"],
        )

    ctx.register_hook("on_session_start", on_session_start)
    ctx.register_hook("on_session_end", on_session_end)
    ctx.register_hook("post_tool_call", post_tool_call)
