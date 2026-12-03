"""Zero-dependency Model Context Protocol (MCP) stdio JSON-RPC 2.0 server."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .analyzer import CodeGraphEngine

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "index_repository",
        "description": "Index or incrementally refresh a repository into the persistent SQLite code knowledge graph.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_root": {"type": "string", "description": "Directory to index (defaults to server root)."},
                "force": {"type": "boolean", "description": "Force full re-parse ignoring SHA-256 cache.", "default": False},
            },
        },
    },
    {
        "name": "search_symbols",
        "description": "Search functions, methods, classes, interfaces, or HTTP routes via FTS5 BM25 + exact matching.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Symbol name, route path, or keyword."},
                "kind": {
                    "type": "string",
                    "description": "Optional filter: function | method | class | interface | module.",
                },
                "limit": {"type": "integer", "default": 15},
            },
            "required": ["query"],
        },
    },
    {
        "name": "analyze_impact",
        "description": "Compute upstream refactor blast radius, affected files, exposed HTTP routes, covering tests, ADR guardrails, and risk score.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Target function, method, or class name."},
                "max_depth": {"type": "integer", "default": 5},
            },
            "required": ["symbol"],
        },
    },
    {
        "name": "trace_call_path",
        "description": "Trace callers, callees, or find the shortest execution path between two symbols (supports cross-stack HTTP route bridges).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Source symbol to trace."},
                "to_symbol": {
                    "type": "string",
                    "description": "Optional destination symbol to compute shortest directed call chain.",
                },
                "direction": {
                    "type": "string",
                    "enum": ["both", "upstream", "downstream"],
                    "default": "both",
                },
                "max_depth": {"type": "integer", "default": 4},
            },
            "required": ["symbol"],
        },
    },
    {
        "name": "get_architecture_overview",
        "description": "Return repository graph counts, PageRank coupling hotspots, Tarjan circular dependency cycles, and Mermaid module map.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "top_k": {"type": "integer", "default": 8},
                "focus_mermaid": {"type": "string", "description": "Optional symbol to center Mermaid diagram on."},
            },
        },
    },
    {
        "name": "manage_adr",
        "description": "Upsert or list Architecture Decision Records (ADRs) bound to file/symbol glob scopes so impact checks surface design constraints.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "upsert"], "default": "list"},
                "adr_id": {"type": "string", "description": "Identifier such as ADR-001 (required for upsert)."},
                "title": {"type": "string"},
                "scope_pattern": {"type": "string", "description": "Comma-separated file or symbol globs."},
                "decision": {"type": "string"},
                "consequences": {"type": "string", "default": ""},
                "status": {"type": "string", "enum": ["accepted", "proposed", "deprecated"], "default": "accepted"},
            },
        },
    },
]


class CodeGraphMCPServer:
    """Stateless-friendly MCP JSON-RPC 2.0 dispatcher backed by SQLite WAL graph storage."""

    def __init__(self, default_root: str | Path = ".", db_path: str | Path | None = None) -> None:
        self.default_root = Path(default_root).resolve()
        self.db_path = db_path
        self._indexed_once = False

    def _open_engine(self, workspace_override: str | None = None) -> CodeGraphEngine:
        if workspace_override:
            root = Path(workspace_override).resolve()
            return CodeGraphEngine(root)
        return CodeGraphEngine(self.default_root, db_path=self.db_path)

    def _ensure_indexed(self, engine: CodeGraphEngine) -> None:
        if not self._indexed_once and engine.store.summary_counts()["files"] == 0:
            engine.index_workspace()
            self._indexed_once = True

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any] | None:
        method = req.get("method", "")
        req_id = req.get("id")
        params = req.get("params") or {}

        # JSON-RPC notifications (no id) require no response payload
        if req_id is None and method.startswith("notifications/"):
            return None

        try:
            if method == "initialize":
                client_proto = params.get("protocolVersion", "2024-11-05")
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": client_proto,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "codegraph-mcp-lite", "version": __version__},
                    },
                }
            if method == "ping":
                return {"jsonrpc": "2.0", "id": req_id, "result": {}}
            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}
            if method == "tools/call":
                tool_name = params.get("name", "")
                tool_args = params.get("arguments") or {}
                payload = self._dispatch_tool(tool_name, tool_args)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                        "isError": False,
                    },
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        except Exception as exc:
            if method == "tools/call":
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}],
                        "isError": True,
                    },
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32603, "message": str(exc)},
            }

    def _dispatch_tool(self, name: str, args: dict[str, Any]) -> Any:
        ws_override = args.get("workspace_root")
        with self._open_engine(ws_override) as engine:
            if name == "index_repository":
                stats = engine.index_workspace(force=bool(args.get("force", False)))
                self._indexed_once = True
                return {"status": "ok", "stats": stats.to_dict(), "summary": engine.store.summary_counts()}

            self._ensure_indexed(engine)

            if name == "search_symbols":
                hits = engine.store.search_symbols(
                    query=str(args.get("query", "")),
                    kind=args.get("kind"),
                    limit=int(args.get("limit", 15)),
                )
                return {"count": len(hits), "symbols": [h.to_dict() for h in hits]}

            if name == "analyze_impact":
                report = engine.analyze_impact(
                    symbol_query=str(args["symbol"]),
                    max_depth=int(args.get("max_depth", 5)),
                )
                return report.to_dict()

            if name == "trace_call_path":
                return engine.trace_call_path(
                    symbol_query=str(args["symbol"]),
                    direction=str(args.get("direction", "both")),
                    max_depth=int(args.get("max_depth", 4)),
                    to_symbol=args.get("to_symbol"),
                )

            if name == "get_architecture_overview":
                overview = engine.architecture_overview(top_k=int(args.get("top_k", 8)))
                if args.get("focus_mermaid"):
                    overview["focused_mermaid"] = engine.export_mermaid(focus=str(args["focus_mermaid"]))
                return overview

            if name == "manage_adr":
                action = str(args.get("action", "list"))
                if action == "upsert":
                    for req_field in ("adr_id", "title", "scope_pattern", "decision"):
                        if not args.get(req_field):
                            raise ValueError(f"Missing required ADR field for upsert: {req_field}")
                    rec = engine.store.upsert_adr(
                        adr_id=str(args["adr_id"]),
                        title=str(args["title"]),
                        scope_pattern=str(args["scope_pattern"]),
                        decision=str(args["decision"]),
                        consequences=str(args.get("consequences", "")),
                        status=str(args.get("status", "accepted")),
                    )
                    return {"status": "upserted", "adr": rec.to_dict()}
                return {"adrs": [a.to_dict() for a in engine.store.list_adrs()]}

            raise ValueError(f"Unknown MCP tool: {name}")

    def serve_stdio(self) -> None:
        """Serve MCP requests over stdin/stdout supporting both JSONL and Content-Length framing."""
        stdin = sys.stdin.buffer
        stdout = sys.stdout.buffer

        while True:
            first_line = stdin.readline()
            if not first_line:
                break
            stripped = first_line.strip()
            if not stripped:
                continue

            use_headers = False
            if stripped.lower().startswith(b"content-length:"):
                use_headers = True
                length = int(stripped.split(b":", 1)[1].strip())
                while True:
                    hdr = stdin.readline()
                    if not hdr or hdr in (b"\r\n", b"\n"):
                        break
                raw_body = stdin.read(length)
            else:
                raw_body = stripped

            try:
                req = json.loads(raw_body.decode("utf-8"))
            except json.JSONDecodeError:
                continue

            resp = self.handle_request(req)
            if resp is None:
                continue
            encoded = json.dumps(resp, ensure_ascii=False).encode("utf-8")
            if use_headers:
                stdout.write(f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii") + encoded)
            else:
                stdout.write(encoded + b"\n")
            stdout.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run codegraph-mcp-lite stdio MCP server.")
    parser.add_argument("--root", default=".", help="Default workspace root to index and query.")
    parser.add_argument("--db", default=None, help="Optional custom SQLite database file path.")
    args = parser.parse_args(argv)
    server = CodeGraphMCPServer(default_root=args.root, db_path=args.db)
    server.serve_stdio()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
