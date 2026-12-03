"""Persistent SQLite WAL + FTS5 knowledge graph store and ADR memory ledger."""

from __future__ import annotations

import datetime as dt
import fnmatch
import sqlite3
from pathlib import Path
from typing import Any

from .models import ADRRecord, GraphEdge, RawReference, SymbolNode


class CodeGraphStore:
    """Zero-dependency SQLite graph store supporting incremental SHA-256 indexing and FTS5 search."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self._fts_enabled = False
        self._init_schema()

    def __enter__(self) -> CodeGraphStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        if getattr(self, "conn", None) is not None:
            self.conn.close()
            self.conn = None  # type: ignore[assignment]

    def _init_schema(self) -> None:
        cur = self.conn.cursor()
        if self.db_path != ":memory:":
            cur.execute("PRAGMA journal_mode=WAL;")
        cur.execute("PRAGMA synchronous=NORMAL;")
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS files (
                file_path TEXT PRIMARY KEY,
                sha256 TEXT NOT NULL,
                language TEXT NOT NULL,
                line_count INTEGER NOT NULL,
                byte_size INTEGER NOT NULL,
                indexed_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS symbols (
                symbol_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                qualified_name TEXT NOT NULL,
                kind TEXT NOT NULL,
                language TEXT NOT NULL,
                file_path TEXT NOT NULL,
                start_line INTEGER NOT NULL,
                end_line INTEGER NOT NULL,
                signature TEXT NOT NULL DEFAULT '',
                docstring TEXT NOT NULL DEFAULT '',
                route_meta TEXT NOT NULL DEFAULT ''
            );

            CREATE INDEX IF NOT EXISTS idx_symbols_file ON symbols(file_path);
            CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(name);
            CREATE INDEX IF NOT EXISTS idx_symbols_kind ON symbols(kind);

            CREATE TABLE IF NOT EXISTS raw_refs (
                file_path TEXT NOT NULL,
                source_id TEXT NOT NULL,
                line INTEGER NOT NULL,
                ref_kind TEXT NOT NULL,
                target_expr TEXT NOT NULL,
                hint_type TEXT NOT NULL DEFAULT ''
            );

            CREATE INDEX IF NOT EXISTS idx_raw_refs_file ON raw_refs(file_path);

            CREATE TABLE IF NOT EXISTS edges (
                source_id TEXT NOT NULL,
                target_id TEXT NOT NULL,
                edge_type TEXT NOT NULL,
                file_path TEXT NOT NULL,
                line INTEGER NOT NULL,
                confidence TEXT NOT NULL,
                PRIMARY KEY (source_id, target_id, edge_type, line)
            );

            CREATE INDEX IF NOT EXISTS idx_edges_source ON edges(source_id);
            CREATE INDEX IF NOT EXISTS idx_edges_target ON edges(target_id);
            CREATE INDEX IF NOT EXISTS idx_edges_type ON edges(edge_type);

            CREATE TABLE IF NOT EXISTS adrs (
                adr_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'accepted',
                scope_pattern TEXT NOT NULL,
                decision TEXT NOT NULL,
                consequences TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );
            """
        )
        try:
            cur.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS symbols_fts USING fts5(
                    symbol_id UNINDEXED,
                    name,
                    qualified_name,
                    signature,
                    docstring,
                    route_meta,
                    file_path,
                    tokenize = 'unicode61 tokenchars "_./"'
                );
                """
            )
            self._fts_enabled = True
        except sqlite3.OperationalError:
            self._fts_enabled = False
        self.conn.commit()

    def get_indexed_file_hashes(self) -> dict[str, str]:
        rows = self.conn.execute("SELECT file_path, sha256 FROM files").fetchall()
        return {r["file_path"]: r["sha256"] for r in rows}

    def remove_files(self, file_paths: list[str]) -> None:
        if not file_paths:
            return
        with self.conn:
            for fp in file_paths:
                self.conn.execute("DELETE FROM files WHERE file_path = ?", (fp,))
                self.conn.execute("DELETE FROM symbols WHERE file_path = ?", (fp,))
                self.conn.execute("DELETE FROM raw_refs WHERE file_path = ?", (fp,))
                if self._fts_enabled:
                    self.conn.execute("DELETE FROM symbols_fts WHERE file_path = ?", (fp,))

    def upsert_parsed_file(
        self,
        file_path: str,
        sha256: str,
        language: str,
        line_count: int,
        byte_size: int,
        symbols: list[SymbolNode],
        refs: list[RawReference],
    ) -> None:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self.conn:
            self.conn.execute("DELETE FROM symbols WHERE file_path = ?", (file_path,))
            self.conn.execute("DELETE FROM raw_refs WHERE file_path = ?", (file_path,))
            if self._fts_enabled:
                self.conn.execute("DELETE FROM symbols_fts WHERE file_path = ?", (file_path,))

            self.conn.execute(
                """
                INSERT OR REPLACE INTO files (file_path, sha256, language, line_count, byte_size, indexed_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (file_path, sha256, language, line_count, byte_size, now),
            )

            self.conn.executemany(
                """
                INSERT OR REPLACE INTO symbols (
                    symbol_id, name, qualified_name, kind, language,
                    file_path, start_line, end_line, signature, docstring, route_meta
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        s.symbol_id,
                        s.name,
                        s.qualified_name,
                        s.kind,
                        s.language,
                        s.file_path,
                        s.start_line,
                        s.end_line,
                        s.signature,
                        s.docstring,
                        s.route_meta,
                    )
                    for s in symbols
                ],
            )

            if self._fts_enabled and symbols:
                self.conn.executemany(
                    """
                    INSERT INTO symbols_fts (
                        symbol_id, name, qualified_name, signature, docstring, route_meta, file_path
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            s.symbol_id,
                            s.name,
                            s.qualified_name,
                            s.signature,
                            s.docstring,
                            s.route_meta,
                            s.file_path,
                        )
                        for s in symbols
                    ],
                )

            if refs:
                self.conn.executemany(
                    """
                    INSERT INTO raw_refs (file_path, source_id, line, ref_kind, target_expr, hint_type)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [(r.file_path, r.source_id, r.line, r.ref_kind, r.target_expr, r.hint_type) for r in refs],
                )

    def replace_all_edges(self, edges: list[GraphEdge]) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM edges")
            if edges:
                self.conn.executemany(
                    """
                    INSERT OR IGNORE INTO edges (source_id, target_id, edge_type, file_path, line, confidence)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [(e.source_id, e.target_id, e.edge_type, e.file_path, e.line, e.confidence) for e in edges],
                )

    def load_all_symbols(self) -> list[SymbolNode]:
        rows = self.conn.execute("SELECT * FROM symbols ORDER BY file_path, start_line").fetchall()
        return [self._row_to_symbol(r) for r in rows]

    def load_all_raw_refs(self) -> list[RawReference]:
        rows = self.conn.execute("SELECT * FROM raw_refs").fetchall()
        return [
            RawReference(
                file_path=r["file_path"],
                source_id=r["source_id"],
                line=r["line"],
                ref_kind=r["ref_kind"],
                target_expr=r["target_expr"],
                hint_type=r["hint_type"],
            )
            for r in rows
        ]

    def load_all_edges(self) -> list[GraphEdge]:
        rows = self.conn.execute("SELECT * FROM edges ORDER BY file_path, line").fetchall()
        return [self._row_to_edge(r) for r in rows]

    def get_symbol(self, symbol_id: str) -> SymbolNode | None:
        row = self.conn.execute("SELECT * FROM symbols WHERE symbol_id = ?", (symbol_id,)).fetchone()
        return self._row_to_symbol(row) if row else None

    def search_symbols(self, query: str, kind: str | None = None, limit: int = 15) -> list[SymbolNode]:
        q = query.strip()
        if not q:
            sql = "SELECT * FROM symbols WHERE kind != 'module'"
            params: list[Any] = []
            if kind:
                sql += " AND kind = ?"
                params.append(kind)
            sql += " ORDER BY file_path, start_line LIMIT ?"
            params.append(limit)
            return [self._row_to_symbol(r) for r in self.conn.execute(sql, params).fetchall()]

        # Exact / suffix boost first
        exact_rows = self.conn.execute(
            """
            SELECT * FROM symbols
            WHERE (symbol_id = ? OR qualified_name = ? OR name = ? OR route_meta = ?)
            """
            + (" AND kind = ?" if kind else "")
            + " ORDER BY CASE WHEN symbol_id = ? THEN 0 WHEN qualified_name = ? THEN 1 ELSE 2 END LIMIT ?",
            (
                [q, q, q, q]
                + ([kind] if kind else [])
                + [q, q, limit]
            ),
        ).fetchall()

        seen: set[str] = set()
        results: list[SymbolNode] = []
        for r in exact_rows:
            sym = self._row_to_symbol(r)
            seen.add(sym.symbol_id)
            results.append(sym)

        if len(results) < limit and self._fts_enabled:
            tokens = [t for t in q.replace("::", " ").replace("/", " ").split() if t]
            fts_q = " OR ".join(f'"{t.replace(chr(34), "")}"*' for t in tokens)
            if fts_q:
                try:
                    fts_rows = self.conn.execute(
                        """
                        SELECT s.* FROM symbols_fts f
                        JOIN symbols s ON s.symbol_id = f.symbol_id
                        WHERE symbols_fts MATCH ?
                        """
                        + (" AND s.kind = ?" if kind else "")
                        + " ORDER BY bm25(symbols_fts) LIMIT ?",
                        ([fts_q] + ([kind] if kind else []) + [limit * 2]),
                    ).fetchall()
                    for r in fts_rows:
                        sym = self._row_to_symbol(r)
                        if sym.symbol_id not in seen:
                            seen.add(sym.symbol_id)
                            results.append(sym)
                            if len(results) >= limit:
                                break
                except sqlite3.OperationalError:
                    pass

        if len(results) < limit:
            like_pat = f"%{q}%"
            like_rows = self.conn.execute(
                """
                SELECT * FROM symbols
                WHERE (qualified_name LIKE ? OR signature LIKE ? OR file_path LIKE ? OR route_meta LIKE ?)
                """
                + (" AND kind = ?" if kind else "")
                + " LIMIT ?",
                ([like_pat, like_pat, like_pat, like_pat] + ([kind] if kind else []) + [limit * 2]),
            ).fetchall()
            for r in like_rows:
                sym = self._row_to_symbol(r)
                if sym.symbol_id not in seen:
                    seen.add(sym.symbol_id)
                    results.append(sym)
                    if len(results) >= limit:
                        break

        return results[:limit]

    def summary_counts(self) -> dict[str, Any]:
        files_cnt = self.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        syms_cnt = self.conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]
        edges_cnt = self.conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
        adrs_cnt = self.conn.execute("SELECT COUNT(*) FROM adrs").fetchone()[0]
        by_lang = {
            r["language"]: r["cnt"]
            for r in self.conn.execute("SELECT language, COUNT(*) AS cnt FROM files GROUP BY language").fetchall()
        }
        by_edge = {
            r["edge_type"]: r["cnt"]
            for r in self.conn.execute("SELECT edge_type, COUNT(*) AS cnt FROM edges GROUP BY edge_type").fetchall()
        }
        return {
            "files": files_cnt,
            "symbols": syms_cnt,
            "edges": edges_cnt,
            "adrs": adrs_cnt,
            "languages": by_lang,
            "edge_Breakdown": by_edge,
        }

    # ------------------------------------------------------------------
    # Architecture Decision Records (ADR Memory Ledger)
    # ------------------------------------------------------------------

    def upsert_adr(
        self,
        adr_id: str,
        title: str,
        scope_pattern: str,
        decision: str,
        consequences: str = "",
        status: str = "accepted",
    ) -> ADRRecord:
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        rec = ADRRecord(
            adr_id=adr_id.strip().upper(),
            title=title.strip(),
            status=status.strip().lower(),
            scope_pattern=scope_pattern.strip(),
            decision=decision.strip(),
            consequences=consequences.strip(),
            updated_at=now,
        )
        with self.conn:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO adrs (
                    adr_id, title, status, scope_pattern, decision, consequences, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rec.adr_id,
                    rec.title,
                    rec.status,
                    rec.scope_pattern,
                    rec.decision,
                    rec.consequences,
                    rec.updated_at,
                ),
            )
        return rec

    def list_adrs(self, active_only: bool = False) -> list[ADRRecord]:
        sql = "SELECT * FROM adrs"
        if active_only:
            sql += " WHERE status != 'deprecated'"
        sql += " ORDER BY adr_id"
        rows = self.conn.execute(sql).fetchall()
        return [
            ADRRecord(
                adr_id=r["adr_id"],
                title=r["title"],
                status=r["status"],
                scope_pattern=r["scope_pattern"],
                decision=r["decision"],
                consequences=r["consequences"],
                updated_at=r["updated_at"],
            )
            for r in rows
        ]

    def match_adrs_for_targets(self, targets: list[SymbolNode]) -> list[ADRRecord]:
        adrs = self.list_adrs(active_only=True)
        matched: list[ADRRecord] = []
        for adr in adrs:
            patterns = [p.strip() for p in adr.scope_pattern.split(",") if p.strip()]
            hit = False
            for sym in targets:
                candidates = (sym.file_path, sym.qualified_name, sym.name, sym.symbol_id)
                for pat in patterns:
                    if any(fnmatch.fnmatch(c, pat) or pat in c for c in candidates):
                        hit = True
                        break
                if hit:
                    break
            if hit:
                matched.append(adr)
        return matched

    @staticmethod
    def _row_to_symbol(r: sqlite3.Row) -> SymbolNode:
        return SymbolNode(
            symbol_id=r["symbol_id"],
            name=r["name"],
            qualified_name=r["qualified_name"],
            kind=r["kind"],
            language=r["language"],
            file_path=r["file_path"],
            start_line=r["start_line"],
            end_line=r["end_line"],
            signature=r["signature"],
            docstring=r["docstring"],
            route_meta=r["route_meta"],
        )

    @staticmethod
    def _row_to_edge(r: sqlite3.Row) -> GraphEdge:
        return GraphEdge(
            source_id=r["source_id"],
            target_id=r["target_id"],
            edge_type=r["edge_type"],
            file_path=r["file_path"],
            line=r["line"],
            confidence=r["confidence"],
        )
