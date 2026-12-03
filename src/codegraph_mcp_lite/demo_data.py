"""Synthetic polyglot workspace generator, interactive demo, and token-efficiency benchmark."""

from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path
from typing import Any

from .analyzer import CodeGraphEngine

SAMPLE_FILES: dict[str, str] = {
    "core/crypto.py": '''"""Cryptographic signature primitives for API authentication."""

import hashlib
import hmac


def compute_digest(payload: str, salt: str) -> str:
    """Derive a deterministic SHA-256 hex digest."""
    raw = f"{salt}:{payload}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def verify_hmac_signature(token: str, secret_salt: str) -> bool:
    """Verify constant-time HMAC signature on incoming bearer tokens."""
    if "." not in token:
        return False
    body, sig = token.rsplit(".", 1)
    expected = compute_digest(body, secret_salt)
    return hmac.compare_digest(expected, sig)
''',
    "core/ledger.py": '''"""Immutable double-entry ledger storage engine."""

from __future__ import annotations


class LedgerStore:
    """Append-only financial journal backing billing and refunds."""

    def __init__(self) -> None:
        self._entries: list[dict[str, object]] = []

    def validate_currency(self, currency: str) -> str:
        norm = currency.strip().upper()
        if norm not in {"USD", "EUR", "CNY"}:
            raise ValueError(f"Unsupported currency: {currency}")
        return norm

    def append_entry(self, account_id: str, delta_cents: int, currency: str, idempotency_key: str) -> dict[str, object]:
        """Record an atomic ledger mutation with idempotency protection."""
        ccy = self.validate_currency(currency)
        record = {
            "seq": len(self._entries) + 1,
            "account_id": account_id,
            "delta_cents": delta_cents,
            "currency": ccy,
            "idempotency_key": idempotency_key,
        }
        self._entries.append(record)
        return record
''',
    "services/auth.py": '''"""Session and bearer token verification service."""

from core.crypto import verify_hmac_signature


class AuthGuard:
    """Validates caller credentials before sensitive billing mutations."""

    def __init__(self, salt: str = "prod-v1") -> None:
        self.salt = salt

    def require_principal(self, bearer_token: str) -> str:
        """Authenticate token and return caller account identifier."""
        if not verify_hmac_signature(bearer_token, self.salt):
            raise PermissionError("Invalid bearer signature")
        return bearer_token.split(".", 1)[0]
''',
    "services/gateway.py": '''"""Polymorphic payment gateway abstraction and Stripe adapter."""

from __future__ import annotations


class BasePaymentGateway:
    """Abstract payment rail contract."""

    def authorize_capture(self, account_id: str, amount_cents: int) -> str:
        """Authorize funds on external card network."""
        raise RuntimeError("Base gateway must be subclassed")


class StripeGateway(BasePaymentGateway):
    """Concrete Stripe card processor overriding BasePaymentGateway."""

    def authorize_capture(self, account_id: str, amount_cents: int) -> str:
        if amount_cents <= 0:
            raise ValueError("Amount must be positive")
        return f"ch_{account_id}_{amount_cents}"
''',
    "services/billing.py": '''"""High-level checkout and refund orchestration service."""

from core.ledger import LedgerStore
from plugins.event_bus import publish_domain_event
from services.auth import AuthGuard
from services.gateway import BasePaymentGateway, StripeGateway


class BillingOrchestrator:
    """Coordinates authentication, payment capture, and double-entry ledger writes."""

    def __init__(
        self,
        ledger: LedgerStore | None = None,
        auth: AuthGuard | None = None,
        gateway: BasePaymentGateway | None = None,
    ) -> None:
        self.ledger = ledger or LedgerStore()
        self.auth = auth or AuthGuard()
        self.gateway: BasePaymentGateway = gateway or StripeGateway()

    def process_checkout(self, token: str, amount_cents: int, currency: str, order_id: str) -> dict[str, object]:
        """Authenticate buyer, capture card charge, and append debit entry."""
        account_id = self.auth.require_principal(token)
        charge_id = self.gateway.authorize_capture(account_id, amount_cents)
        entry = self.ledger.append_entry(account_id, -amount_cents, currency, f"chk:{order_id}")
        publish_domain_event("checkout.completed", {"charge_id": charge_id, "seq": entry["seq"]})
        return {"charge_id": charge_id, "ledger_seq": entry["seq"]}

    def issue_refund(self, token: str, amount_cents: int, currency: str, order_id: str) -> dict[str, object]:
        """Authenticate operator and append compensating credit entry."""
        account_id = self.auth.require_principal(token)
        entry = self.ledger.append_entry(account_id, amount_cents, currency, f"rfnd:{order_id}")
        publish_domain_event("refund.issued", {"seq": entry["seq"]})
        return {"refund_seq": entry["seq"]}
''',
    "plugins/event_bus.py": '''"""Internal domain event dispatcher (contains intentional circular import with audit_hook)."""

from plugins.audit_hook import record_compliance_trail


def publish_domain_event(topic: str, payload: dict[str, object]) -> dict[str, object]:
    """Fan out domain events to compliance hooks."""
    record_compliance_trail(topic, payload)
    return {"topic": topic, "delivered": True}
''',
    "plugins/audit_hook.py": '''"""Compliance audit hook that re-emits escalation alerts onto event_bus."""

from plugins.event_bus import publish_domain_event


def record_compliance_trail(topic: str, payload: dict[str, object]) -> None:
    """Persist compliance event; escalates high-value refunds."""
    if topic == "refund.high_risk":
        publish_domain_event("security.alert", payload)
''',
    "api/routes.py": '''"""HTTP API route handlers exposed to web and mobile clients."""

from services.billing import BillingOrchestrator


class _RouterStub:
    def post(self, _path: str):
        def _wrap(fn):
            return fn
        return _wrap

    def get(self, _path: str):
        def _wrap(fn):
            return fn
        return _wrap


app = _RouterStub()
_orchestrator = BillingOrchestrator()


@app.post("/api/v1/checkout")
def post_checkout_endpoint(token: str, amount_cents: int, currency: str, order_id: str) -> dict[str, object]:
    """HTTP POST /api/v1/checkout entrypoint."""
    return _orchestrator.process_checkout(token, amount_cents, currency, order_id)


@app.post("/api/v1/refund")
def post_refund_endpoint(token: str, amount_cents: int, currency: str, order_id: str) -> dict[str, object]:
    """HTTP POST /api/v1/refund entrypoint."""
    return _orchestrator.issue_refund(token, amount_cents, currency, order_id)
''',
    "web/checkout_widget.ts": '''// Frontend TypeScript checkout client bridging to Python FastAPI routes

export interface OrderDraft {
  orderId: string;
  amountCents: number;
  currency: string;
}

export function formatReceiptBadge(seq: number, currency: string): string {
  return `${currency.toUpperCase()}#${seq}`;
}

export class CheckoutWidget {
  async submitOrder(token: string, draft: OrderDraft): Promise<string> {
    const resp = await fetch("/api/v1/checkout", {
      method: "POST",
      body: JSON.stringify({ token, ...draft }),
    });
    const data = await resp.json();
    return formatReceiptBadge(data.ledger_seq, draft.currency);
  }

  async requestOrderRefund(token: string, orderId: string, amountCents: number): Promise<boolean> {
    const resp = await fetch("/api/v1/refund", {
      method: "POST",
      body: JSON.stringify({ token, orderId, amountCents }),
    });
    return resp.ok;
  }
}
''',
    "tests/test_checkout_flow.py": '''"""Automated integration test covering checkout -> ledger pipeline."""

from api.routes import post_checkout_endpoint
from core.crypto import compute_digest


def test_end_to_end_checkout_creates_ledger_entry() -> None:
    sig = compute_digest("acct_42", "prod-v1")
    token = f"acct_42.{sig}"
    res = post_checkout_endpoint(token, 2900, "USD", "ord_9001")
    assert res["ledger_seq"] == 1
''',
}


def materialize_demo_workspace(root: Path, extra_microservices: int = 0) -> int:
    """Write the synthetic polyglot workspace to `root` and return total raw source bytes."""
    total_bytes = 0
    for rel_path, content in SAMPLE_FILES.items():
        fpath = root / rel_path
        fpath.parent.mkdir(parents=True, exist_ok=True)
        raw = content.encode("utf-8")
        fpath.write_bytes(raw)
        total_bytes += len(raw)

    # Optionally synthesize background domain modules to simulate a larger multi-service monorepo
    for idx in range(extra_microservices):
        mod_rel = f"domains/service_{idx:02d}/worker.py"
        body = f'''"""Background domain worker module #{idx:02d}."""

from core.crypto import compute_digest


class DomainWorker{idx:02d}:
    """Processes batch reconciliation jobs for shard {idx:02d}."""

    def normalize_batch_key(self, tenant: str, batch_no: int) -> str:
        return compute_digest(f"{{tenant}}:{{batch_no}}", "shard-{idx:02d}")

    def execute_shard_job(self, tenant: str, items: list[str]) -> dict[str, object]:
        digest = self.normalize_batch_key(tenant, len(items))
        return {{"shard": {idx}, "count": len(items), "digest": digest[:12]}}
'''
        fpath = root / mod_rel
        fpath.parent.mkdir(parents=True, exist_ok=True)
        raw = body.encode("utf-8")
        fpath.write_bytes(raw)
        total_bytes += len(raw)

    return total_bytes


def seed_demo_adrs(engine: CodeGraphEngine) -> None:
    engine.store.upsert_adr(
        adr_id="ADR-001",
        title="Double-Entry Idempotent Ledger Mutations",
        scope_pattern="core/ledger.py, *append_entry*",
        decision="All balance changes MUST pass an explicit idempotency_key to LedgerStore.append_entry; never mutate balances via raw SQL.",
        consequences="Changing append_entry signature impacts checkout, refund, and downstream reconciliation pipelines.",
        status="accepted",
    )
    engine.store.upsert_adr(
        adr_id="ADR-002",
        title="Constant-Time HMAC Token Verification",
        scope_pattern="core/crypto.py, services/auth.py",
        decision="All token checks must use hmac.compare_digest inside verify_hmac_signature to prevent timing side-channels.",
        consequences="Never replace verify_hmac_signature with plain == string comparisons.",
        status="accepted",
    )


def _est_tokens(text: str) -> int:
    return max(1, (len(text) + 3) // 4)


def run_demo_report() -> str:
    """Run an end-to-end zero-config interactive demonstration in an isolated temp directory."""
    lines: list[str] = ["=== codegraph-mcp-lite v0.1.0 Interactive Code Intelligence Demo ===", ""]
    with tempfile.TemporaryDirectory(prefix="codegraph_demo_") as tmp:
        ws = Path(tmp)
        materialize_demo_workspace(ws)
        with CodeGraphEngine(ws) as engine:
            seed_demo_adrs(engine)
            stats = engine.index_workspace()
            counts = engine.store.summary_counts()

            lines.append(
                f"[1] Indexed Polyglot Workspace ({counts['languages']}): "
                f"{stats.total_files} files, {stats.total_symbols} symbols, "
                f"{stats.total_edges} typed edges in {stats.elapsed_ms:.2f} ms"
            )

            # Incremental no-op re-index check
            warm_stats = engine.index_workspace()
            lines.append(
                f"    Incremental warm re-index: {warm_stats.cached_files}/{warm_stats.total_files} SHA-256 cached, "
                f"{warm_stats.reparsed_files} reparsed in {warm_stats.elapsed_ms:.2f} ms"
            )
            lines.append("")

            # Blast radius on LedgerStore.append_entry
            t0 = time.perf_counter()
            impact = engine.analyze_impact("LedgerStore.append_entry", max_depth=5)
            q_ms = (time.perf_counter() - t0) * 1000.0
            lines.append(
                f"[2] Refactor Blast Radius for `{impact.target.qualified_name}` ({impact.target.file_path}:{impact.target.start_line}) [{q_ms:.2f} ms]:"
            )
            lines.append(f"    Risk Rating : {impact.risk_level} ({impact.risk_score}/100)")
            for reason in impact.risk_reasons:
                lines.append(f"    - {reason}")
            lines.append("    Direct & Transitive Dependents:")
            for c in impact.direct_callers + impact.transitive_callers:
                route_tag = f" [Route: {c['route_meta']}]" if c["route_meta"] else ""
                lines.append(
                    f"      depth={c['depth']} [{c['language']}] {c['qualified_name']} "
                    f"({c['call_site']}, via {c['edge_type']}){route_tag}"
                )
            if impact.governed_adrs:
                for adr in impact.governed_adrs:
                    lines.append(f"    ADR Guardrail: [{adr['adr_id']}] {adr['title']} -> {adr['decision']}")
            lines.append("")

            # Cross-stack shortest execution chain: TypeScript CheckoutWidget.submitOrder -> Python LedgerStore.append_entry
            trace = engine.trace_call_path(
                "CheckoutWidget.submitOrder",
                to_symbol="LedgerStore.append_entry",
            )
            lines.append(
                f"[3] Cross-Stack Shortest Call Path (`CheckoutWidget.submitOrder` [TS] -> `LedgerStore.append_entry` [Py]):"
            )
            for hop in trace.get("path", []):
                via_str = f" --({hop['via_edge']} @ {hop['call_site']})--> " if hop["step"] > 0 else "    "
                lines.append(f"    Step {hop['step']}:{via_str}{hop['qualified_name']} [{hop['location']}]")
            lines.append("")

            # Cycle detection & PageRank hotspots
            cycles = engine.detect_cycles()
            hotspots = engine.find_hotspots(top_k=4)
            lines.append("[4] Architectural Hygiene (Tarjan Cycle Detector + PageRank Hotspots):")
            for cyc in cycles["module_import_cycles"]:
                lines.append(f"    ! Circular Module Import: {' <-> '.join(cyc)}")
            for hs in hotspots:
                lines.append(
                    f"    * Hotspot: {hs['qualified_name']} ({hs['location']}) | "
                    f"fan_in={hs['fan_in']}, fan_out={hs['fan_out']}, score={hs['hotspot_score']}"
                )

    return "\n".join(lines)


def run_benchmark_report() -> tuple[str, dict[str, Any]]:
    """Quantify context token savings and query latency vs naive grep + file-reading workflows."""
    with tempfile.TemporaryDirectory(prefix="codegraph_bench_") as tmp:
        ws = Path(tmp)
        materialize_demo_workspace(ws, extra_microservices=32)

        all_source_texts: dict[str, str] = {}
        for p in sorted(ws.rglob("*")):
            if p.is_file() and p.suffix in {".py", ".ts"}:
                all_source_texts[p.relative_to(ws).as_posix()] = p.read_text(encoding="utf-8")

        full_repo_tokens = sum(_est_tokens(txt) for txt in all_source_texts.values())

        with CodeGraphEngine(ws) as engine:
            seed_demo_adrs(engine)
            idx_stats = engine.index_workspace()

            tasks: list[dict[str, Any]] = []

            # Task 1: Full upstream blast radius + ADR + route exposure for LedgerStore.append_entry
            # Without a graph, an agent greps `append_entry`, reads billing.py, greps `process_checkout`/`issue_refund`,
            # reads routes.py, greps `/api/v1/checkout` across web/*.ts and tests/*.py, plus scans docs/ADRs.
            naive_t1_files = [
                fp
                for fp in all_source_texts
                if fp.startswith(("core/", "services/", "api/", "web/", "tests/"))
            ]
            # Multi-turn iterative grep+read overhead (grep output + file contents)
            naive_t1_tokens = sum(_est_tokens(all_source_texts[fp]) for fp in naive_t1_files) + 950
            t0 = time.perf_counter()
            imp = engine.analyze_impact("LedgerStore.append_entry", max_depth=5)
            t1_ms = (time.perf_counter() - t0) * 1000.0
            graph_t1_json = json.dumps(imp.to_dict(), ensure_ascii=False)
            tasks.append(
                {
                    "task": "Cross-stack blast radius (`LedgerStore.append_entry`)",
                    "naive_tokens": naive_t1_tokens,
                    "graph_tokens": _est_tokens(graph_t1_json),
                    "latency_ms": round(t1_ms, 2),
                }
            )

            # Task 2: End-to-end trace TS UI -> FastAPI -> Orchestrator -> Crypto HMAC
            naive_t2_tokens = sum(
                _est_tokens(txt)
                for fp, txt in all_source_texts.items()
                if fp.startswith(("web/", "api/", "services/", "core/"))
            ) + 800
            t0 = time.perf_counter()
            tr = engine.trace_call_path("CheckoutWidget.submitOrder", to_symbol="verify_hmac_signature")
            t2_ms = (time.perf_counter() - t0) * 1000.0
            graph_t2_json = json.dumps(tr, ensure_ascii=False)
            tasks.append(
                {
                    "task": "6-hop trace (`submitOrder` -> `verify_hmac_signature`)",
                    "naive_tokens": naive_t2_tokens,
                    "graph_tokens": _est_tokens(graph_t2_json),
                    "latency_ms": round(t2_ms, 2),
                }
            )

            # Task 3: Repo-wide circular import detection across all 42 modules
            naive_t3_tokens = full_repo_tokens
            t0 = time.perf_counter()
            cyc = engine.detect_cycles()
            t3_ms = (time.perf_counter() - t0) * 1000.0
            graph_t3_json = json.dumps(cyc, ensure_ascii=False)
            tasks.append(
                {
                    "task": f"Repo-wide circular import audit ({idx_stats.total_files} files)",
                    "naive_tokens": naive_t3_tokens,
                    "graph_tokens": _est_tokens(graph_t3_json),
                    "latency_ms": round(t3_ms, 2),
                }
            )

            # Task 4: Top-5 PageRank coupling hotspots across entire monorepo
            naive_t4_tokens = full_repo_tokens
            t0 = time.perf_counter()
            hs = engine.find_hotspots(top_k=5)
            t4_ms = (time.perf_counter() - t0) * 1000.0
            graph_t4_json = json.dumps(hs, ensure_ascii=False)
            tasks.append(
                {
                    "task": f"Top-5 coupling hotspots ({idx_stats.total_symbols} symbols)",
                    "naive_tokens": naive_t4_tokens,
                    "graph_tokens": _est_tokens(graph_t4_json),
                    "latency_ms": round(t4_ms, 2),
                }
            )

    total_naive = sum(t["naive_tokens"] for t in tasks)
    total_graph = sum(t["graph_tokens"] for t in tasks)
    pct_saved = round((1.0 - total_graph / max(1, total_naive)) * 100.0, 1)

    rows = [
        "=== codegraph-mcp-lite Context Token & Latency Benchmark ===",
        f"Indexed Monorepo: {idx_stats.total_files} files | {idx_stats.total_symbols} symbols | "
        f"{idx_stats.total_edges} edges | Cold index: {idx_stats.elapsed_ms:.1f} ms",
        "",
        "| Agent Engineering Query                                | Naive Tok | Graph Tok | Savings | Latency |",
        "| ------------------------------------------------------ | --------: | --------: | ------: | ------: |",
    ]
    for item in tasks:
        sav = (1.0 - item["graph_tokens"] / max(1, item["naive_tokens"])) * 100.0
        rows.append(
            f"| {item['task']:<54} | {item['naive_tokens']:>9,} | {item['graph_tokens']:>9,} | "
            f"{-sav:>6.1f}% | {item['latency_ms']:>5.2f}ms |"
        )
    rows.append(
        "| ------------------------------------------------------ | --------: | --------: | ------: | ------: |"
    )
    avg_lat = sum(t["latency_ms"] for t in tasks) / len(tasks)
    rows.append(
        f"| TOTAL / AVERAGE                                        | {total_naive:>9,} | {total_graph:>9,} | "
        f"{-pct_saved:>6.1f}% | {avg_lat:>5.2f}ms |"
    )
    rows.append("")
    rows.append(
        f"Summary: Eliminated {total_naive - total_graph:,} exploration tokens ({pct_saved}% reduction) "
        f"with {avg_lat:.2f} ms average query latency."
    )

    metrics = {
        "files": idx_stats.total_files,
        "symbols": idx_stats.total_symbols,
        "edges": idx_stats.total_edges,
        "total_naive_tokens": total_naive,
        "total_graph_tokens": total_graph,
        "savings_pct": pct_saved,
        "tasks": tasks,
    }
    return "\n".join(rows), metrics
