"""Zero-dependency stdio MCP server exposing cross-agent session history and long-term memory."""
import json
import sys

from .daemon import run_once
from .store import SyncStore, canonical_project_key

TOOLS = [
    {
        "name": "get_latest_context",
        "description": (
            "Read the most recent cross-agent & cross-device conversation context for seamless handoff ('接力'). "
            "Pass `project` (local path or project_key) to scope to one project, or omit it for the latest active thread."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Optional local project directory path or project_key"},
                "limit": {"type": "integer", "description": "Max turns to return (default 16)", "default": 16},
            },
        },
    },
    {
        "name": "search_history",
        "description": "Full-text search across all synced conversations (isolated Claude, host Claude, Codex, Antigravity, all devices).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search keywords (SQLite FTS5 syntax)"},
                "project": {"type": "string", "description": "Optional local project path or project_key"},
                "limit": {"type": "integer", "description": "Max matches (default 12)", "default": 12},
            },
            "required": ["query"],
        },
    },
    {
        "name": "list_recent_sessions",
        "description": "List recent sessions across all synced agents and devices.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "Max sessions (default 10)", "default": 10},
            },
        },
    },
    {
        "name": "append_memory",
        "description": "Append a durable long-term memory note to the Obsidian-compatible knowledge base (synced across devices).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "note": {"type": "string", "description": "Concise, reusable fact, architectural decision, or preference"},
                "project": {"type": "string", "description": "Optional local project path or project_key (omit for global memory)"},
            },
            "required": ["note"],
        },
    },
]


def _resolve_project(raw):
    if not raw:
        return None
    if raw.startswith(("git:", "dir:")) or raw == "global":
        return raw
    pk, _ = canonical_project_key(raw)
    return pk if pk != "global" else raw


def handle_request(req: dict, store: SyncStore, sync_before_read: bool = True):
    req_id = req.get("id")
    method = req.get("method")
    params = req.get("params") or {}

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "agent-sync", "version": "0.2.0"},
            },
        }
    if method == "notifications/initialized":
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        try:
            # Refresh local logs quickly before reading so handoffs are always up to the second
            if sync_before_read and name in ("get_latest_context", "search_history", "list_recent_sessions"):
                run_once(store, do_git=False)

            if name == "get_latest_context":
                pk = _resolve_project(args.get("project"))
                limit = max(1, min(int(args.get("limit", 16)), 50))
                text = store.build_handoff_pack(project_key=pk, limit=limit)
            elif name == "search_history":
                q = str(args.get("query", "")).strip()
                pk = _resolve_project(args.get("project"))
                limit = max(1, min(int(args.get("limit", 12)), 40))
                rows = store.search(q, limit=limit, project_key=pk)
                if not rows:
                    text = "(No matching history entries found.)"
                else:
                    parts = []
                    for r in rows:
                        parts.append(
                            f"[{r['ts']}] ({r['device']} / {r['agent']} / {r['project_key']}) {r['role']}:\n{r['text'][:800]}"
                        )
                    text = "\n\n---\n\n".join(parts)
            elif name == "list_recent_sessions":
                limit = max(1, min(int(args.get("limit", 10)), 30))
                sessions = store.list_recent_sessions(limit=limit)
                text = json.dumps(sessions, ensure_ascii=False, indent=2)
            elif name == "append_memory":
                note = str(args.get("note", "")).strip()
                pk = _resolve_project(args.get("project"))
                path = store.append_memory(note, project_key=pk)
                text = f"Saved long-term memory to {path}"
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {name}"},
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": text}]},
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"isError": True, "content": [{"type": "text", "text": f"Error: {exc}"}]},
            }

    if req_id is None:
        return None
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown method: {method}"}}


def serve_stdio(store: SyncStore):
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = handle_request(req, store)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
