"""Zero-config CLI entrypoint for codegraph-mcp-lite."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .analyzer import CodeGraphEngine
from .demo_data import run_benchmark_report, run_demo_report
from .mcp_server import CodeGraphMCPServer


def _ensure_UTF8_stdio() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def _auto_index_if_empty(engine: CodeGraphEngine) -> None:
    if engine.store.summary_counts()["files"] == 0:
        engine.index_workspace()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codegraph-mcp-lite",
        description="Zero-dependency local code knowledge graph, call-chain tracer & refactor blast-radius analyzer.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    # index
    p_idx = sub.add_parser("index", help="Index or incrementally refresh a repository.")
    p_idx.add_argument("root", nargs="?", default=".", help="Workspace directory (default: .)")
    p_idx.add_argument("--db", default=None, help="Custom SQLite graph path.")
    p_idx.add_argument("--force", action="store_true", help="Force full re-index ignoring SHA-256 cache.")
    p_idx.add_argument("--json", action="store_true", help="Emit JSON output.")

    # search
    p_srch = sub.add_parser("search", help="Search symbols via FTS5 BM25 + exact boost.")
    p_srch.add_argument("query", help="Symbol name, HTTP route, or keyword.")
    p_srch.add_argument("--root", default=".", help="Workspace directory.")
    p_srch.add_argument("--db", default=None)
    p_srch.add_argument("--kind", default=None, help="Filter by kind (function, method, class, interface, module).")
    p_srch.add_argument("--limit", type=int, default=12)
    p_srch.add_argument("--json", action="store_true")

    # impact
    p_imp = sub.add_parser("impact", help="Analyze upstream refactor blast radius and risk score.")
    p_imp.add_argument("symbol", help="Target symbol name or qualified name.")
    p_imp.add_argument("--root", default=".", help="Workspace directory.")
    p_imp.add_argument("--db", default=None)
    p_imp.add_argument("--depth", type=int, default=5)
    p_imp.add_argument("--json", action="store_true")

    # trace
    p_tr = sub.add_parser("trace", help="Trace upstream callers, downstream callees, or shortest path (--to).")
    p_tr.add_argument("symbol", help="Starting symbol.")
    p_tr.add_argument("--to", dest="to_symbol", default=None, help="Target symbol for shortest execution path.")
    p_tr.add_argument("--direction", choices=["both", "upstream", "downstream"], default="both")
    p_tr.add_argument("--depth", type=int, default=4)
    p_tr.add_argument("--root", default=".", help="Workspace directory.")
    p_tr.add_argument("--db", default=None)
    p_tr.add_argument("--json", action="store_true")

    # hotspots
    p_hs = sub.add_parser("hotspots", help="Rank coupling bottlenecks via PageRank + fan-in/fan-out.")
    p_hs.add_argument("--root", default=".", help="Workspace directory.")
    p_hs.add_argument("--db", default=None)
    p_hs.add_argument("--top", type=int, default=10)
    p_hs.add_argument("--json", action="store_true")

    # cycles
    p_cyc = sub.add_parser("cycles", help="Detect circular module imports and recursive call cycles via Tarjan SCC.")
    p_cyc.add_argument("--root", default=".", help="Workspace directory.")
    p_cyc.add_argument("--db", default=None)
    p_cyc.add_argument("--json", action="store_true")

    # mermaid
    p_mmd = sub.add_parser("mermaid", help="Export Mermaid flowchart of module dependencies or symbol neighborhood.")
    p_mmd.add_argument("--focus", default=None, help="Optional symbol to center call graph around.")
    p_mmd.add_argument("--root", default=".", help="Workspace directory.")
    p_mmd.add_argument("--db", default=None)
    p_mmd.add_argument("--max-nodes", type=int, default=20)

    # adr
    p_adr = sub.add_parser("adr", help="Manage Architecture Decision Records linked to code scopes.")
    p_adr.add_argument("action", choices=["list", "add"], nargs="?", default="list")
    p_adr.add_argument("--id", dest="adr_id", default=None, help="e.g. ADR-001")
    p_adr.add_argument("--title", default=None)
    p_adr.add_argument("--scope", default=None, help="Comma-separated file/symbol glob patterns.")
    p_adr.add_argument("--decision", default=None)
    p_adr.add_argument("--consequences", default="")
    p_adr.add_argument("--status", default="accepted", choices=["accepted", "proposed", "deprecated"])
    p_adr.add_argument("--root", default=".", help="Workspace directory.")
    p_adr.add_argument("--db", default=None)
    p_adr.add_argument("--json", action="store_true")

    # demo & benchmark & mcp
    sub.add_parser("demo", help="Run zero-config polyglot demo (TS + Python FastAPI + Ledger + ADRs).")
    p_bench = sub.add_parser("benchmark", help="Run context token savings & sub-5ms latency benchmark.")
    p_bench.add_argument("--json", action="store_true")

    p_mcp = sub.add_parser("mcp", help="Start stdio JSON-RPC 2.0 MCP server.")
    p_mcp.add_argument("--root", default=".", help="Default workspace directory.")
    p_mcp.add_argument("--db", default=None)

    return parser


def main(argv: list[str] | None = None) -> int:
    _ensure_UTF8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        print(run_demo_report())
        return 0

    if args.command == "benchmark":
        text, metrics = run_benchmark_report()
        if args.json:
            print(json.dumps(metrics, ensure_ascii=False, indent=2))
        else:
            print(text)
        return 0

    if args.command == "mcp":
        server = CodeGraphMCPServer(default_root=args.root, db_path=args.db)
        server.serve_stdio()
        return 0

    root_dir = Path(getattr(args, "root", ".")).resolve()
    db_path = getattr(args, "db", None)

    with CodeGraphEngine(root_dir, db_path=db_path) as engine:
        if args.command == "index":
            stats = engine.index_workspace(force=args.force)
            summary = engine.store.summary_counts()
            if args.json:
                print(json.dumps({"stats": stats.to_dict(), "summary": summary}, ensure_ascii=False, indent=2))
            else:
                print(
                    f"[INDEXED] {root_dir}\n"
                    f"  Files   : {stats.total_files} total ({stats.reparsed_files} parsed, {stats.cached_files} cached, {stats.removed_files} pruned)\n"
                    f"  Graph   : {stats.total_symbols} symbols | {stats.total_edges} typed edges\n"
                    f"  Elapsed : {stats.elapsed_ms:.2f} ms"
                )
            return 0

        _auto_index_if_empty(engine)

        if args.command == "search":
            hits = engine.store.search_symbols(args.query, kind=args.kind, limit=args.limit)
            if args.json:
                print(json.dumps([h.to_dict() for h in hits], ensure_ascii=False, indent=2))
            else:
                print(f"Found {len(hits)} symbol(s) for '{args.query}':")
                for h in hits:
                    r_tag = f" [{h.route_meta}]" if h.route_meta else ""
                    print(f"  - [{h.kind:<9}] {h.qualified_name} ({h.file_path}:{h.start_line}) :: {h.signature}{r_tag}")
            return 0

        if args.command == "impact":
            report = engine.analyze_impact(args.symbol, max_depth=args.depth)
            if args.json:
                print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
            else:
                t = report.target
                print(f"Impact Analysis for `{t.qualified_name}` ({t.file_path}:{t.start_line})")
                print(f"Risk Score : {report.risk_level} ({report.risk_score}/100)")
                for r in report.risk_reasons:
                    print(f"  * {r}")
                if report.direct_callers or report.transitive_callers:
                    print("Dependents :")
                    for c in report.direct_callers + report.transitive_callers:
                        print(
                            f"  [d={c['depth']}] {c['qualified_name']} ({c['call_site']}, {c['edge_type']})"
                        )
                if report.governed_adrs:
                    print("Active ADRs:")
                    for a in report.governed_adrs:
                        print(f"  [{a['adr_id']}] {a['title']}: {a['decision']}")
            return 0

        if args.command == "trace":
            res = engine.trace_call_path(
                args.symbol,
                direction=args.direction,
                max_depth=args.depth,
                to_symbol=args.to_symbol,
            )
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            elif "error" in res:
                print(f"[ERROR] {res['error']}", file=sys.stderr)
                return 1
            elif res.get("mode") == "shortest_path":
                if not res["reachable"]:
                    print(f"No directed call path from `{args.symbol}` to `{args.to_symbol}`.")
                else:
                    print(f"Shortest path ({res['hop_count']} hops):")
                    for hop in res["path"]:
                        via = f"via {hop['via_edge']} @ {hop['call_site']} -> " if hop["step"] > 0 else ""
                        print(f"  {hop['step']}. {via}{hop['qualified_name']} ({hop['location']})")
            else:
                sym = res["symbol"]
                print(f"Call Trace around `{sym['qualified_name']}` ({sym['file_path']}:{sym['start_line']}):")
                if "callers" in res:
                    print(f"  Upstream Callers ({len(res['callers'])}):")
                    for c in res["callers"]:
                        print(f"    [<- d={c['depth']}] {c['qualified_name']} ({c['call_site']})")
                if "callees" in res:
                    print(f"  Downstream Callees ({len(res['callees'])}):")
                    for c in res["callees"]:
                        print(f"    [-> d={c['depth']}] {c['qualified_name']} ({c['file_path']}:{c['line']})")
            return 0

        if args.command == "hotspots":
            hs = engine.find_hotspots(top_k=args.top)
            if args.json:
                print(json.dumps(hs, ensure_ascii=False, indent=2))
            else:
                print(f"Top {len(hs)} Architectural Hotspots:")
                for idx, item in enumerate(hs, 1):
                    print(
                        f"  {idx:>2}. {item['qualified_name']:<36} ({item['location']}) "
                        f"fan_in={item['fan_in']} fan_out={item['fan_out']} score={item['hotspot_score']}"
                    )
            return 0

        if args.command == "cycles":
            cyc = engine.detect_cycles()
            if args.json:
                print(json.dumps(cyc, ensure_ascii=False, indent=2))
            else:
                m_cyc = cyc["module_import_cycles"]
                s_cyc = cyc["symbol_call_cycles"]
                print(f"Module Import Cycles ({len(m_cyc)}):")
                for comp in m_cyc:
                    print(f"  - {' <-> '.join(comp)}")
                print(f"Symbol Call Cycles ({len(s_cyc)}):")
                for comp in s_cyc:
                    print(f"  - {' <-> '.join(comp)}")
            return 0

        if args.command == "mermaid":
            print(engine.export_mermaid(focus=args.focus, max_nodes=args.max_nodes))
            return 0

        if args.command == "adr":
            if args.action == "add":
                if not (args.adr_id and args.title and args.scope and args.decision):
                    parser.error("`adr add` requires --id, --title, --scope, and --decision")
                rec = engine.store.upsert_adr(
                    adr_id=args.adr_id,
                    title=args.title,
                    scope_pattern=args.scope,
                    decision=args.decision,
                    consequences=args.consequences,
                    status=args.status,
                )
                print(json.dumps(rec.to_dict(), ensure_ascii=False, indent=2) if args.json else f"[SAVED] {rec.adr_id}: {rec.title}")
            else:
                adrs = engine.store.list_adrs()
                if args.json:
                    print(json.dumps([a.to_dict() for a in adrs], ensure_ascii=False, indent=2))
                else:
                    print(f"Stored ADRs ({len(adrs)}):")
                    for a in adrs:
                        print(f"  [{a.adr_id}] ({a.status}) {a.title} | scope={a.scope_pattern}\n    Decision: {a.decision}")
            return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
