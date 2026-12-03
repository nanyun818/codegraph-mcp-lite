"""Core data structures for the persistent code knowledge graph."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class SymbolNode:
    symbol_id: str
    name: str
    qualified_name: str
    kind: str  # module | class | function | method | interface
    language: str  # python | typescript | javascript | go
    file_path: str
    start_line: int
    end_line: int
    signature: str = ""
    docstring: str = ""
    route_meta: str = ""  # e.g. "POST /api/v1/checkout"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RawReference:
    file_path: str
    source_id: str
    line: int
    ref_kind: str  # CALLS | IMPORTS | INHERITS | ROUTE_CALL
    target_expr: str
    hint_type: str = ""


@dataclass(frozen=True)
class GraphEdge:
    source_id: str
    target_id: str
    edge_type: str  # CALLS | IMPORTS | INHERITS | OVERRIDES | CALLS_ROUTE
    file_path: str
    line: int
    confidence: str  # exact | imported | route-bridge | heuristic

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ADRRecord:
    adr_id: str
    title: str
    status: str  # accepted | proposed | deprecated
    scope_pattern: str
    decision: str
    consequences: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class IndexStats:
    total_files: int = 0
    reparsed_files: int = 0
    cached_files: int = 0
    removed_files: int = 0
    total_symbols: int = 0
    total_edges: int = 0
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ImpactReport:
    target: SymbolNode
    risk_score: int
    risk_level: str  # LOW | MEDIUM | HIGH | CRITICAL
    risk_reasons: list[str] = field(default_factory=list)
    direct_callers: list[dict[str, Any]] = field(default_factory=list)
    transitive_callers: list[dict[str, Any]] = field(default_factory=list)
    affected_files: list[str] = field(default_factory=list)
    exposed_routes: list[dict[str, Any]] = field(default_factory=list)
    covering_tests: list[dict[str, Any]] = field(default_factory=list)
    governed_adrs: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["target"] = self.target.to_dict()
        return data
