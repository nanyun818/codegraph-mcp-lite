"""Cross-file symbol linker, BFS blast-radius analyzer, call-path tracer, PageRank hotspots & cycle detector."""

from __future__ import annotations

import hashlib
import os
import re
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

from .models import GraphEdge, ImpactReport, IndexStats, RawReference, SymbolNode
from .parsers import detect_language, parse_source_file
from .store import CodeGraphStore

IGNORE_DIRS = {
    ".git",
    "__pycache__",
    ".pytest_cache",
    "node_modules",
    ".venv",
    "venv",
    "env",
    "dist",
    "build",
    ".codegraph",
    ".mypy_cache",
    ".ruff_cache",
    ".viking",
}


def _module_keys_for_file(file_path: str) -> list[str]:
    """Generate dotted module aliases for a POSIX relative path."""
    no_ext = re.sub(r"\.(py|ts|tsx|js|mjs|jsx|go)$", "", file_path)
    keys: list[str] = []
    for candidate in (no_ext, no_ext[4:] if no_ext.startswith("src/") else no_ext):
        dotted = candidate.replace("/", ".")
        if dotted.endswith(".__init__"):
            pkg = dotted[: -len(".__init__")]
            if pkg and pkg not in keys:
                keys.append(pkg)
        if dotted.endswith(".index"):
            pkg = dotted[: -len(".index")]
            if pkg and pkg not in keys:
                keys.append(pkg)
        if dotted and dotted not in keys:
            keys.append(dotted)
    return keys


def _is_test_symbol(sym: SymbolNode) -> bool:
    parts = sym.file_path.lower().split("/")
    fname = parts[-1]
    return (
        "tests" in parts
        or "test" in parts
        or fname.startswith("test_")
        or fname.endswith("_test.py")
        or ".test." in fname
        or ".spec." in fname
        or sym.name.startswith("test_")
    )


class CodeGraphEngine:
    """High-level code intelligence engine combining incremental indexing and graph algorithms."""

    def __init__(self, workspace_root: str | Path, db_path: str | Path | None = None) -> None:
        self.root = Path(workspace_root).resolve()
        resolved_db = db_path if db_path is not None else (self.root / ".codegraph" / "graph.sqlite3")
        self.store = CodeGraphStore(resolved_db)

    def __enter__(self) -> CodeGraphEngine:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        self.store.close()

    # ------------------------------------------------------------------
    # 1. Incremental Repository Indexing & Cross-File Graph Linking
    # ------------------------------------------------------------------

    def index_workspace(self, force: bool = False) -> IndexStats:
        t0 = time.perf_counter()
        stats = IndexStats()
        existing_hashes = {} if force else self.store.get_indexed_file_hashes()
        seen_paths: set[str] = set()

        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = sorted(
                d for d in dirnames if d not in IGNORE_DIRS and not d.endswith(".egg-info")
            )
            for fname in sorted(filenames):
                fpath = Path(dirpath) / fname
                lang = detect_language(fpath)
                if not lang:
                    continue
                rel_posix = fpath.relative_to(self.root).as_posix()
                seen_paths.add(rel_posix)
                stats.total_files += 1

                try:
                    raw_bytes = fpath.read_bytes()
                except OSError:
                    continue
                digest = hashlib.sha256(raw_bytes).hexdigest()

                if not force and existing_hashes.get(rel_posix) == digest:
                    stats.cached_files += 1
                    continue

                source = raw_bytes.decode("utf-8", errors="replace")
                symbols, refs = parse_source_file(rel_posix, source, lang)
                self.store.upsert_parsed_file(
                    file_path=rel_posix,
                    sha256=digest,
                    language=lang,
                    line_count=max(1, len(source.splitlines())),
                    byte_size=len(raw_bytes),
                    symbols=symbols,
                    refs=refs,
                )
                stats.reparsed_files += 1

        stale_paths = sorted(set(existing_hashes.keys()) - seen_paths)
        if stale_paths:
            self.store.remove_files(stale_paths)
            stats.removed_files = len(stale_paths)

        if force or stats.reparsed_files > 0 or stats.removed_files > 0:
            self._rebuild_graph_edges()

        counts = self.store.summary_counts()
        stats.total_symbols = counts["symbols"]
        stats.total_edges = counts["edges"]
        stats.elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return stats

    def _rebuild_graph_edges(self) -> None:
        symbols = self.store.load_all_symbols()
        raw_refs = self.store.load_all_raw_refs()

        by_id: dict[str, SymbolNode] = {s.symbol_id: s for s in symbols}
        module_by_key: dict[str, SymbolNode] = {}
        by_file_qual: dict[tuple[str, str], SymbolNode] = {}
        by_file_name: dict[tuple[str, str], list[SymbolNode]] = defaultdict(list)
        by_qual_global: dict[str, list[SymbolNode]] = defaultdict(list)
        by_name_global: dict[str, list[SymbolNode]] = defaultdict(list)
        routes_exact: dict[str, list[SymbolNode]] = defaultdict(list)
        routes_by_path: dict[str, list[SymbolNode]] = defaultdict(list)
        classes_by_name: dict[str, list[SymbolNode]] = defaultdict(list)

        for sym in symbols:
            by_file_qual[(sym.file_path, sym.qualified_name)] = sym
            if sym.kind == "module":
                for mkey in _module_keys_for_file(sym.file_path):
                    module_by_key.setdefault(mkey, sym)
            else:
                by_file_name[(sym.file_path, sym.name)].append(sym)
                by_qual_global[sym.qualified_name].append(sym)
                by_name_global[sym.name].append(sym)
                if sym.kind == "class":
                    classes_by_name[sym.name].append(sym)
                if sym.route_meta:
                    routes_exact[sym.route_meta.upper()].append(sym)
                    parts = sym.route_meta.split(" ", 1)
                    if len(parts) == 2:
                        routes_by_path[parts[1]].append(sym)

        edges: list[GraphEdge] = []
        class_bases: dict[str, list[SymbolNode]] = defaultdict(list)  # child_symbol_id -> [base SymbolNode]

        def resolve_imported_symbol(mod_dotted: str, sym_name: str) -> SymbolNode | None:
            mod_node = module_by_key.get(mod_dotted)
            if mod_node:
                hit = by_file_qual.get((mod_node.file_path, sym_name))
                if hit:
                    return hit
                hits = by_file_name.get((mod_node.file_path, sym_name), [])
                if len(hits) == 1:
                    return hits[0]
            # Handle `import pkg.submod` where mod_dotted itself is a submodule
            sub_mod = module_by_key.get(f"{mod_dotted}.{sym_name}")
            if sub_mod:
                return sub_mod
            return None

        # Pass 1: Resolve INHERITS and IMPORTS
        for ref in raw_refs:
            if ref.ref_kind == "IMPORTS":
                target_mod = module_by_key.get(ref.target_expr)
                if not target_mod:
                    # Try suffix match for local subpackages
                    for k, mnode in module_by_key.items():
                        if k.endswith(f".{ref.target_expr}"):
                            target_mod = mnode
                            break
                if target_mod and target_mod.symbol_id != ref.source_id:
                    edges.append(
                        GraphEdge(
                            source_id=ref.source_id,
                            target_id=target_mod.symbol_id,
                            edge_type="IMPORTS",
                            file_path=ref.file_path,
                            line=ref.line,
                            confidence="exact",
                        )
                    )
            elif ref.ref_kind == "INHERITS":
                base_sym: SymbolNode | None = None
                conf = "exact"
                if ref.hint_type.startswith("import:") and "::" in ref.hint_type:
                    imp_spec = ref.hint_type[len("import:") :]
                    mod_d, sname = imp_spec.split("::", 1)
                    base_sym = resolve_imported_symbol(mod_d, sname)
                    conf = "imported"
                if not base_sym:
                    base_sym = by_file_qual.get((ref.file_path, ref.target_expr))
                if not base_sym:
                    cands = classes_by_name.get(ref.target_expr.split(".")[-1], [])
                    if len(cands) == 1:
                        base_sym = cands[0]
                        conf = "heuristic"
                if base_sym and base_sym.symbol_id != ref.source_id:
                    class_bases[ref.source_id].append(base_sym)
                    edges.append(
                        GraphEdge(
                            source_id=ref.source_id,
                            target_id=base_sym.symbol_id,
                            edge_type="INHERITS",
                            file_path=ref.file_path,
                            line=ref.line,
                            confidence=conf,
                        )
                    )

        # Helper to find a method on a class or its ancestor classes
        def find_method_in_hierarchy(cls_sym: SymbolNode, method_name: str) -> SymbolNode | None:
            visited: set[str] = set()
            queue: deque[SymbolNode] = deque([cls_sym])
            while queue:
                cur = queue.popleft()
                if cur.symbol_id in visited:
                    continue
                visited.add(cur.symbol_id)
                direct = by_file_qual.get((cur.file_path, f"{cur.qualified_name}.{method_name}"))
                if direct:
                    return direct
                for base in class_bases.get(cur.symbol_id, []):
                    queue.append(base)
            return None

        # Synthesize OVERRIDES edges for subclass methods overriding ancestor methods
        for child_id, bases in class_bases.items():
            child_cls = by_id.get(child_id)
            if not child_cls:
                continue
            child_methods = [
                s
                for s in symbols
                if s.file_path == child_cls.file_path
                and s.kind == "method"
                and s.qualified_name.startswith(f"{child_cls.qualified_name}.")
            ]
            for m in child_methods:
                if m.name == "__init__":
                    continue
                for base in bases:
                    anc_method = find_method_in_hierarchy(base, m.name)
                    if anc_method and anc_method.symbol_id != m.symbol_id:
                        edges.append(
                            GraphEdge(
                                source_id=m.symbol_id,
                                target_id=anc_method.symbol_id,
                                edge_type="OVERRIDES",
                                file_path=m.file_path,
                                line=m.start_line,
                                confidence="exact",
                            )
                        )

        # Pass 2: Resolve ROUTE_CALL and CALLS
        for ref in raw_refs:
            if ref.ref_kind == "ROUTE_CALL":
                hits = routes_exact.get(ref.target_expr.upper()) or routes_by_path.get(
                    ref.target_expr.split(" ", 1)[-1], []
                )
                for h in hits:
                    if h.symbol_id != ref.source_id:
                        edges.append(
                            GraphEdge(
                                source_id=ref.source_id,
                                target_id=h.symbol_id,
                                edge_type="CALLS_ROUTE",
                                file_path=ref.file_path,
                                line=ref.line,
                                confidence="route-bridge",
                            )
                        )
                continue

            if ref.ref_kind != "CALLS":
                continue

            target_sym: SymbolNode | None = None
            confidence = "exact"

            # 1. `self.method()` inside a class hierarchy
            if ref.hint_type.startswith("self:") and "." in ref.target_expr:
                cls_name, mname = ref.target_expr.rsplit(".", 1)
                cls_sym = by_file_qual.get((ref.file_path, cls_name))
                if cls_sym:
                    target_sym = find_method_in_hierarchy(cls_sym, mname)

            # 2. Direct imported function/class `from pkg.mod import fn`
            if not target_sym and ref.hint_type.startswith("import:") and "::" in ref.hint_type:
                imp_spec = ref.hint_type[len("import:") :]
                mod_d, sname = imp_spec.split("::", 1)
                target_sym = resolve_imported_symbol(mod_d, sname)
                confidence = "imported"
                # Also record module-level dependency if resolved cross-file
                if target_sym and target_sym.file_path != ref.file_path:
                    src_mod = f"{ref.file_path}::<module>"
                    dst_mod = f"{target_sym.file_path}::<module>"
                    if src_mod in by_id and dst_mod in by_id:
                        edges.append(
                            GraphEdge(
                                source_id=src_mod,
                                target_id=dst_mod,
                                edge_type="IMPORTS",
                                file_path=ref.file_path,
                                line=ref.line,
                                confidence="imported",
                            )
                        )

            # 3. Typed receiver whose class was imported (`self.ledger.append` -> `LedgerStore.append`)
            if not target_sym and ref.hint_type.startswith("import_class:") and "." in ref.target_expr:
                imp_spec = ref.hint_type[len("import_class:") :]
                _, mname = ref.target_expr.rsplit(".", 1)
                if "::" in imp_spec:
                    mod_d, cname = imp_spec.split("::", 1)
                    cls_sym = resolve_imported_symbol(mod_d, cname)
                    if cls_sym and cls_sym.kind == "class":
                        target_sym = find_method_in_hierarchy(cls_sym, mname)
                        confidence = "imported"
                    elif not cls_sym:
                        # Might be an imported module alias `import services.ledger as ledger`
                        target_sym = resolve_imported_symbol(f"{mod_d}.{cname}", mname) or resolve_imported_symbol(
                            cname, mname
                        )
                        confidence = "imported"

            # 4. Locally typed receiver (`svc: BillingService` -> `BillingService.charge`)
            if not target_sym and ref.hint_type.startswith("type:") and "." in ref.target_expr:
                cname = ref.hint_type[len("type:") :]
                _, mname = ref.target_expr.rsplit(".", 1)
                cls_sym = by_file_qual.get((ref.file_path, cname))
                if not cls_sym:
                    cands = classes_by_name.get(cname, [])
                    if len(cands) == 1:
                        cls_sym = cands[0]
                        confidence = "imported"
                if cls_sym:
                    target_sym = find_method_in_hierarchy(cls_sym, mname)

            # 5. Same-file qualified or top-level symbol
            if not target_sym:
                target_sym = by_file_qual.get((ref.file_path, ref.target_expr))
                if not target_sym:
                    same_file_hits = by_file_name.get((ref.file_path, ref.target_expr), [])
                    if len(same_file_hits) == 1:
                        target_sym = same_file_hits[0]

            # 6. Unique global qualified or short-name fallback
            if not target_sym:
                q_hits = by_qual_global.get(ref.target_expr, [])
                if len(q_hits) == 1:
                    target_sym = q_hits[0]
                    confidence = "heuristic"
                elif "." not in ref.target_expr:
                    n_hits = [s for s in by_name_global.get(ref.target_expr, []) if s.kind != "module"]
                    if len(n_hits) == 1:
                        target_sym = n_hits[0]
                        confidence = "heuristic"
                else:
                    _, mname = ref.target_expr.rsplit(".", 1)
                    m_hits = [s for s in by_name_global.get(mname, []) if s.kind == "method"]
                    if len(m_hits) == 1:
                        target_sym = m_hits[0]
                        confidence = "heuristic"

            if target_sym and target_sym.symbol_id != ref.source_id:
                edges.append(
                    GraphEdge(
                        source_id=ref.source_id,
                        target_id=target_sym.symbol_id,
                        edge_type="CALLS",
                        file_path=ref.file_path,
                        line=ref.line,
                        confidence=confidence,
                    )
                )

        self.store.replace_all_edges(edges)

    # ------------------------------------------------------------------
    # 2. Symbol Resolution & Call-Path Tracing
    # ------------------------------------------------------------------

    def resolve_symbol(self, query: str) -> SymbolNode | None:
        hits = self.store.search_symbols(query, limit=5)
        if not hits:
            return None
        non_mod = [h for h in hits if h.kind != "module"]
        return non_mod[0] if non_mod else hits[0]

    def trace_call_path(
        self,
        symbol_query: str,
        direction: str = "both",
        max_depth: int = 4,
        to_symbol: str | None = None,
    ) -> dict[str, Any]:
        start = self.resolve_symbol(symbol_query)
        if not start:
            return {"error": f"Symbol not found: {symbol_query}"}

        symbols = {s.symbol_id: s for s in self.store.load_all_symbols()}
        edges = self.store.load_all_edges()
        call_types = {"CALLS", "CALLS_ROUTE", "OVERRIDES"}

        outgoing: dict[str, list[GraphEdge]] = defaultdict(list)
        incoming: dict[str, list[GraphEdge]] = defaultdict(list)
        for e in edges:
            if e.edge_type in call_types:
                outgoing[e.source_id].append(e)
                incoming[e.target_id].append(e)

        if to_symbol:
            goal = self.resolve_symbol(to_symbol)
            if not goal:
                return {"error": f"Destination symbol not found: {to_symbol}"}
            path = self._shortest_call_path(start.symbol_id, goal.symbol_id, outgoing, symbols)
            return {
                "mode": "shortest_path",
                "from": start.to_dict(),
                "to": goal.to_dict(),
                "reachable": bool(path),
                "hop_count": max(0, len(path) - 1) if path else None,
                "path": path,
            }

        result: dict[str, Any] = {"symbol": start.to_dict(), "max_depth": max_depth}
        if direction in ("both", "upstream", "callers"):
            result["callers"] = self._bfs_layers(start.symbol_id, incoming, symbols, max_depth, reverse=True)
        if direction in ("both", "downstream", "callees"):
            result["callees"] = self._bfs_layers(start.symbol_id, outgoing, symbols, max_depth, reverse=False)
        return result

    def _shortest_call_path(
        self,
        src_id: str,
        dst_id: str,
        outgoing: dict[str, list[GraphEdge]],
        symbols: dict[str, SymbolNode],
    ) -> list[dict[str, Any]]:
        if src_id == dst_id:
            s = symbols[src_id]
            return [{"step": 0, "symbol_id": s.symbol_id, "qualified_name": s.qualified_name, "location": f"{s.file_path}:{s.start_line}"}]

        # Allow polymorphic jump: if A calls Base.m and Sub.m OVERRIDES Base.m, Base.m can dispatch to Sub.m
        dispatch_adj: dict[str, list[GraphEdge]] = defaultdict(list)
        for u, elist in outgoing.items():
            for e in elist:
                if e.edge_type == "OVERRIDES":
                    # Sub.m -> Base.m in storage; runtime dispatch can flow Base.m -> Sub.m
                    dispatch_adj[e.target_id].append(
                        GraphEdge(
                            source_id=e.target_id,
                            target_id=e.source_id,
                            edge_type="DISPATCHES_OVERRIDE",
                            file_path=e.file_path,
                            line=e.line,
                            confidence=e.confidence,
                        )
                    )
                else:
                    dispatch_adj[u].append(e)

        prev: dict[str, tuple[str, GraphEdge]] = {}
        visited = {src_id}
        queue: deque[str] = deque([src_id])

        while queue:
            cur = queue.popleft()
            for edge in dispatch_adj.get(cur, []):
                nxt = edge.target_id
                if nxt in visited or nxt not in symbols:
                    continue
                visited.add(nxt)
                prev[nxt] = (cur, edge)
                if nxt == dst_id:
                    queue.clear()
                    break
                queue.append(nxt)

        if dst_id not in prev:
            return []

        chain: list[tuple[str, GraphEdge | None]] = [(dst_id, None)]
        cur = dst_id
        while cur != src_id:
            parent_id, via_edge = prev[cur]
            chain.append((parent_id, via_edge))
            cur = parent_id
        chain.reverse()

        formatted: list[dict[str, Any]] = []
        for idx, (sid, _next_edge) in enumerate(chain):
            sym = symbols[sid]
            via = chain[idx - 1][1] if idx > 0 else None
            formatted.append(
                {
                    "step": idx,
                    "symbol_id": sym.symbol_id,
                    "qualified_name": sym.qualified_name,
                    "kind": sym.kind,
                    "language": sym.language,
                    "location": f"{sym.file_path}:{sym.start_line}",
                    "route_meta": sym.route_meta,
                    "via_edge": via.edge_type if via else "START",
                    "call_site": f"{via.file_path}:{via.line}" if via else "",
                }
            )
        return formatted

    def _bfs_layers(
        self,
        root_id: str,
        adj: dict[str, list[GraphEdge]],
        symbols: dict[str, SymbolNode],
        max_depth: int,
        reverse: bool,
    ) -> list[dict[str, Any]]:
        visited = {root_id}
        queue: deque[tuple[str, int]] = deque([(root_id, 0)])
        layers: list[dict[str, Any]] = []

        while queue:
            cur_id, depth = queue.popleft()
            if depth >= max_depth:
                continue
            for edge in adj.get(cur_id, []):
                neighbor_id = edge.source_id if reverse else edge.target_id
                if neighbor_id in visited or neighbor_id not in symbols:
                    continue
                visited.add(neighbor_id)
                nsym = symbols[neighbor_id]
                layers.append(
                    {
                        "depth": depth + 1,
                        "symbol_id": nsym.symbol_id,
                        "qualified_name": nsym.qualified_name,
                        "kind": nsym.kind,
                        "language": nsym.language,
                        "file_path": nsym.file_path,
                        "line": nsym.start_line,
                        "edge_type": edge.edge_type,
                        "call_site": f"{edge.file_path}:{edge.line}",
                        "confidence": edge.confidence,
                        "route_meta": nsym.route_meta,
                    }
                )
                queue.append((neighbor_id, depth + 1))
        return layers

    # ------------------------------------------------------------------
    # 3. Refactor Blast-Radius & Risk Analyzer
    # ------------------------------------------------------------------

    def analyze_impact(self, symbol_query: str, max_depth: int = 5) -> ImpactReport:
        target = self.resolve_symbol(symbol_query)
        if not target:
            raise ValueError(f"Symbol not found in knowledge graph: {symbol_query}")

        symbols = {s.symbol_id: s for s in self.store.load_all_symbols()}
        edges = self.store.load_all_edges()

        reverse_adj: dict[str, list[GraphEdge]] = defaultdict(list)
        override_bases: dict[str, list[GraphEdge]] = defaultdict(list)
        for e in edges:
            if e.edge_type in ("CALLS", "CALLS_ROUTE", "OVERRIDES", "INHERITS"):
                reverse_adj[e.target_id].append(e)
            if e.edge_type == "OVERRIDES":
                override_bases[e.source_id].append(e)

        # Seed reverse BFS; if target overrides a base method, callers of that base method may hit target polymorphically
        visited = {target.symbol_id}
        queue: deque[tuple[str, int]] = deque([(target.symbol_id, 0)])
        for base_edge in override_bases.get(target.symbol_id, []):
            if base_edge.target_id not in visited and base_edge.target_id in symbols:
                visited.add(base_edge.target_id)
                queue.append((base_edge.target_id, 0))

        direct_callers: list[dict[str, Any]] = []
        transitive_callers: list[dict[str, Any]] = []
        affected_sym_nodes: list[SymbolNode] = [target]

        while queue:
            cur_id, depth = queue.popleft()
            if depth >= max_depth:
                continue
            for edge in reverse_adj.get(cur_id, []):
                caller_id = edge.source_id
                if caller_id in visited or caller_id not in symbols:
                    continue
                visited.add(caller_id)
                csym = symbols[caller_id]
                affected_sym_nodes.append(csym)
                item = {
                    "depth": depth + 1,
                    "symbol_id": csym.symbol_id,
                    "qualified_name": csym.qualified_name,
                    "kind": csym.kind,
                    "language": csym.language,
                    "file_path": csym.file_path,
                    "start_line": csym.start_line,
                    "edge_type": edge.edge_type,
                    "call_site": f"{edge.file_path}:{edge.line}",
                    "confidence": edge.confidence,
                    "route_meta": csym.route_meta,
                }
                if depth + 1 == 1:
                    direct_callers.append(item)
                else:
                    transitive_callers.append(item)
                queue.append((caller_id, depth + 1))

        affected_files = sorted({s.file_path for s in affected_sym_nodes})
        exposed_routes = [
            {
                "route": s.route_meta,
                "handler": s.qualified_name,
                "location": f"{s.file_path}:{s.start_line}",
            }
            for s in affected_sym_nodes
            if s.route_meta
        ]
        covering_tests = [
            {
                "test_symbol": s.qualified_name,
                "location": f"{s.file_path}:{s.start_line}",
            }
            for s in affected_sym_nodes
            if _is_test_symbol(s) and s.symbol_id != target.symbol_id
        ]
        governed_adrs = [a.to_dict() for a in self.store.match_adrs_for_targets(affected_sym_nodes)]

        # Deterministic risk scoring (0 - 100)
        non_test_dependents = [
            s for s in affected_sym_nodes if s.symbol_id != target.symbol_id and not _is_test_symbol(s)
        ]
        cross_lang = len({s.language for s in affected_sym_nodes}) > 1
        score = min(35, len(direct_callers) * 9) + min(25, len(transitive_callers) * 5)
        score += min(15, max(0, len(affected_files) - 1) * 4)
        if exposed_routes:
            score += min(15, len(exposed_routes) * 8)
        if cross_lang:
            score += 8
        if governed_adrs:
            score += 10
        if non_test_dependents and not covering_tests:
            score += 12
        score = min(100, score)

        if score >= 75:
            level = "CRITICAL"
        elif score >= 50:
            level = "HIGH"
        elif score >= 25:
            level = "MEDIUM"
        else:
            level = "LOW"

        reasons: list[str] = [
            f"{len(direct_callers)} direct + {len(transitive_callers)} transitive dependents across {len(affected_files)} file(s)"
        ]
        if exposed_routes:
            reasons.append(f"Touches {len(exposed_routes)} public HTTP route(s): {', '.join(r['route'] for r in exposed_routes)}")
        if cross_lang:
            reasons.append("Cross-language blast radius detected (backend <-> frontend caller bridge)")
        if governed_adrs:
            reasons.append(f"Governed by active ADR constraint(s): {', '.join(a['adr_id'] for a in governed_adrs)}")
        if covering_tests:
            reasons.append(f"Covered by {len(covering_tests)} automated test symbol(s)")
        elif non_test_dependents:
            reasons.append("Warning: 0 automated tests currently trace to this symbol")

        return ImpactReport(
            target=target,
            risk_score=score,
            risk_level=level,
            risk_reasons=reasons,
            direct_callers=direct_callers,
            transitive_callers=transitive_callers,
            affected_files=affected_files,
            exposed_routes=exposed_routes,
            covering_tests=covering_tests,
            governed_adrs=governed_adrs,
        )

    # ------------------------------------------------------------------
    # 4. PageRank Coupling Hotspots, Circular Dependencies & Mermaid Map
    # ------------------------------------------------------------------

    def find_hotspots(self, top_k: int = 10) -> list[dict[str, Any]]:
        symbols = [s for s in self.store.load_all_symbols() if s.kind != "module" and not _is_test_symbol(s)]
        if not symbols:
            return []
        sym_map = {s.symbol_id: s for s in symbols}
        edges = [
            e
            for e in self.store.load_all_edges()
            if e.edge_type in ("CALLS", "CALLS_ROUTE", "OVERRIDES")
            and e.source_id in sym_map
            and e.target_id in sym_map
        ]

        n = len(symbols)
        ids = [s.symbol_id for s in symbols]
        out_neighbors: dict[str, set[str]] = defaultdict(set)
        in_neighbors: dict[str, set[str]] = defaultdict(set)
        for e in edges:
            out_neighbors[e.source_id].add(e.target_id)
            in_neighbors[e.target_id].add(e.source_id)

        # Iterative PageRank
        damping = 0.85
        ranks = {sid: 1.0 / n for sid in ids}
        for _ in range(25):
            sink_sum = sum(ranks[sid] for sid in ids if not out_neighbors[sid])
            next_ranks: dict[str, float] = {}
            base_val = (1.0 - damping) / n + damping * (sink_sum / n)
            for sid in ids:
                contrib = sum(ranks[caller] / len(out_neighbors[caller]) for caller in in_neighbors[sid])
                next_ranks[sid] = base_val + damping * contrib
            ranks = next_ranks

        ranked: list[dict[str, Any]] = []
        for sid in ids:
            sym = sym_map[sid]
            fan_in = len(in_neighbors[sid])
            fan_out = len(out_neighbors[sid])
            ranked.append(
                {
                    "symbol_id": sid,
                    "qualified_name": sym.qualified_name,
                    "kind": sym.kind,
                    "language": sym.language,
                    "location": f"{sym.file_path}:{sym.start_line}",
                    "fan_in": fan_in,
                    "fan_out": fan_out,
                    "pagerank": round(ranks[sid], 5),
                    "hotspot_score": round(ranks[sid] * 1000 + fan_in * 3.5 + fan_out * 1.2, 2),
                }
            )
        ranked.sort(key=lambda x: (x["hotspot_score"], x["fan_in"]), reverse=True)
        return ranked[:top_k]

    def detect_cycles(self) -> dict[str, list[list[str]]]:
        symbols = {s.symbol_id: s for s in self.store.load_all_symbols()}
        edges = self.store.load_all_edges()

        mod_adj: dict[str, set[str]] = defaultdict(set)
        call_adj: dict[str, set[str]] = defaultdict(set)
        for e in edges:
            if e.edge_type == "IMPORTS":
                s_mod = symbols.get(e.source_id)
                t_mod = symbols.get(e.target_id)
                if s_mod and t_mod and s_mod.file_path != t_mod.file_path:
                    mod_adj[s_mod.file_path].add(t_mod.file_path)
            elif e.edge_type == "CALLS" and e.source_id in symbols and e.target_id in symbols:
                call_adj[e.source_id].add(e.target_id)

        mod_cycles = self._tarjan_cycles(mod_adj)
        raw_call_cycles = self._tarjan_cycles(call_adj)
        call_cycles = [
            [f"{symbols[sid].file_path}::{symbols[sid].qualified_name}" for sid in comp]
            for comp in raw_call_cycles
        ]
        return {
            "module_import_cycles": mod_cycles,
            "symbol_call_cycles": call_cycles,
        }

    @staticmethod
    def _tarjan_cycles(adj: dict[str, set[str]]) -> list[list[str]]:
        index = 0
        indices: dict[str, int] = {}
        lowlink: dict[str, int] = {}
        stack: list[str] = []
        on_stack: set[str] = set()
        cycles: list[list[str]] = []

        all_nodes = sorted(set(adj.keys()) | {v for vs in adj.values() for v in vs})

        def strongconnect(v: str) -> None:
            nonlocal index
            indices[v] = index
            lowlink[v] = index
            index += 1
            stack.append(v)
            on_stack.add(v)

            for w in sorted(adj.get(v, ())):
                if w not in indices:
                    strongconnect(w)
                    lowlink[v] = min(lowlink[v], lowlink[w])
                elif w in on_stack:
                    lowlink[v] = min(lowlink[v], indices[w])

            if lowlink[v] == indices[v]:
                comp: list[str] = []
                while True:
                    w = stack.pop()
                    on_stack.remove(w)
                    comp.append(w)
                    if w == v:
                        break
                if len(comp) > 1:
                    comp.reverse()
                    cycles.append(comp)
                elif len(comp) == 1 and comp[0] in adj.get(comp[0], ()):
                    cycles.append(comp)

        for node in all_nodes:
            if node not in indices:
                strongconnect(node)
        return cycles

    def export_mermaid(self, focus: str | None = None, mode: str = "modules", max_nodes: int = 20) -> str:
        symbols = {s.symbol_id: s for s in self.store.load_all_symbols()}
        edges = self.store.load_all_edges()
        lines = ["flowchart LR"]
        node_ids: dict[str, str] = {}

        def alias_for(key: str, label: str) -> str:
            if key not in node_ids:
                nid = f"N{len(node_ids) + 1}"
                safe_lbl = label.replace('"', "'")
                node_ids[key] = nid
                lines.append(f'    {nid}["{safe_lbl}"]')
            return node_ids[key]

        if focus:
            trace = self.trace_call_path(focus, direction="both", max_depth=2)
            if "error" in trace:
                return f"flowchart LR\n    ERR[\"{trace['error']}\"]"
            center = trace["symbol"]
            c_key = center["symbol_id"]
            alias_for(c_key, f"{center['qualified_name']} ({center['file_path']})")

            rendered_pairs: set[tuple[str, str, str]] = set()
            for item in trace.get("callers", [])[: max_nodes // 2]:
                if item["depth"] == 1:
                    u = alias_for(item["symbol_id"], f"{item['qualified_name']} ({item['file_path']})")
                    v = alias_for(c_key, f"{center['qualified_name']} ({center['file_path']})")
                    rendered_pairs.add((u, v, item["edge_type"]))
            for item in trace.get("callees", [])[: max_nodes // 2]:
                if item["depth"] == 1:
                    u = alias_for(c_key, f"{center['qualified_name']} ({center['file_path']})")
                    v = alias_for(item["symbol_id"], f"{item['qualified_name']} ({item['file_path']})")
                    rendered_pairs.add((u, v, item["edge_type"]))
            for u, v, etype in sorted(rendered_pairs):
                lines.append(f"    {u} -->|{etype}| {v}")
            return "\n".join(lines)

        if mode == "modules":
            seen_mod_edges: set[tuple[str, str, str]] = set()
            for e in edges:
                s = symbols.get(e.source_id)
                t = symbols.get(e.target_id)
                if not s or not t or s.file_path == t.file_path:
                    continue
                if e.edge_type in ("IMPORTS", "CALLS_ROUTE"):
                    tag = "HTTP" if e.edge_type == "CALLS_ROUTE" else "imports"
                    seen_mod_edges.add((s.file_path, t.file_path, tag))
            for src_fp, dst_fp, tag in sorted(seen_mod_edges):
                if len(node_ids) >= max_nodes and (src_fp not in node_ids or dst_fp not in node_ids):
                    continue
                u = alias_for(src_fp, src_fp)
                v = alias_for(dst_fp, dst_fp)
                lines.append(f"    {u} -->|{tag}| {v}")
        return "\n".join(lines)

    def architecture_overview(self, top_k: int = 8) -> dict[str, Any]:
        return {
            "summary": self.store.summary_counts(),
            "hotspots": self.find_hotspots(top_k=top_k),
            "cycles": self.detect_cycles(),
            "adrs": [a.to_dict() for a in self.store.list_adrs(active_only=True)],
            "mermaid_modules": self.export_mermaid(mode="modules", max_nodes=20),
        }
