"""Unit tests for AST/polyglot structural parsers and incremental SQLite indexing."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from codegraph_mcp_lite.analyzer import CodeGraphEngine
from codegraph_mcp_lite.parsers import parse_polyglot_file, parse_python_file


class TestParsersAndIncrementalIndex(unittest.TestCase):
    def test_python_ast_extracts_routes_inheritance_and_attr_types(self) -> None:
        src = '''"""Sample module."""
from services.ledger import LedgerClient

class BaseHandler:
    def validate(self, x: int) -> bool:
        return x > 0

class CheckoutHandler(BaseHandler):
    def __init__(self, ledger: LedgerClient) -> None:
        self.ledger = ledger

    @app.post("/api/orders")
    async def create_order(self, amount: int) -> dict:
        """Create customer order."""
        self.validate(amount)
        return self.ledger.record(amount)
'''
        symbols, refs = parse_python_file("api/orders.py", src)
        by_qual = {s.qualified_name: s for s in symbols}

        self.assertIn("<module>", by_qual)
        self.assertIn("BaseHandler", by_qual)
        self.assertIn("CheckoutHandler", by_qual)
        self.assertIn("CheckoutHandler.create_order", by_qual)

        create_sym = by_qual["CheckoutHandler.create_order"]
        self.assertEqual(create_sym.route_meta, "POST /api/orders")
        self.assertIn("async def create_order", create_sym.signature)
        self.assertEqual(create_sym.docstring, "Create customer order.")

        call_targets = {(r.target_expr, r.hint_type) for r in refs if r.ref_kind == "CALLS"}
        self.assertIn(("CheckoutHandler.validate", "self:CheckoutHandler"), call_targets)
        self.assertIn(("LedgerClient.record", "import_class:services.ledger::LedgerClient"), call_targets)

    def test_python_syntax_error_graceful_fallback(self) -> None:
        broken = "def oops(:\n    pass\n"
        symbols, refs = parse_python_file("broken.py", broken)
        self.assertEqual(len(symbols), 1)
        self.assertEqual(symbols[0].kind, "module")
        self.assertEqual(refs, [])

    def test_polyglot_ts_masks_braces_in_strings_and_comments(self) -> None:
        ts_src = '''
// Comment with unbalanced brace { and function fake() {
import { formatBadge } from "./formatter";

export class OrderPanel {
  async payNow(orderId: string): Promise<string> {
    const tricky = "string with } and { braces";
    const resp = await fetch("/api/v1/checkout", { method: "POST" });
    return formatBadge(orderId);
  }
}
'''
        symbols, refs = parse_polyglot_file("web/panel.ts", ts_src, "typescript")
        by_qual = {s.qualified_name: s for s in symbols}
        self.assertIn("OrderPanel", by_qual)
        self.assertIn("OrderPanel.payNow", by_qual)
        self.assertNotIn("fake", by_qual)

        route_refs = [r for r in refs if r.ref_kind == "ROUTE_CALL"]
        self.assertEqual(len(route_refs), 1)
        self.assertEqual(route_refs[0].target_expr, "POST /api/v1/checkout")

    def test_go_receiver_method_extraction(self) -> None:
        go_src = '''package billing

func NormalizeCents(v int) int {
    return v * 100
}

func (s *BillingServer) ChargeAccount(id string, v int) int {
    cents := NormalizeCents(v)
    return cents
}
'''
        symbols, refs = parse_polyglot_file("cmd/server.go", go_src, "go")
        by_qual = {s.qualified_name: s for s in symbols}
        self.assertIn("NormalizeCents", by_qual)
        self.assertIn("BillingServer.ChargeAccount", by_qual)
        self.assertEqual(by_qual["BillingServer.ChargeAccount"].kind, "method")
        self.assertTrue(any(r.target_expr == "NormalizeCents" for r in refs))

    def test_incremental_sha256_caching_and_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "a.py").write_text("def alpha() -> int:\n    return 1\n", encoding="utf-8")
            (ws / "b.py").write_text("from a import alpha\n\ndef beta() -> int:\n    return alpha()\n", encoding="utf-8")

            with CodeGraphEngine(ws) as engine:
                cold = engine.index_workspace()
                self.assertEqual(cold.total_files, 2)
                self.assertEqual(cold.reparsed_files, 2)
                self.assertEqual(cold.cached_files, 0)

                warm = engine.index_workspace()
                self.assertEqual(warm.reparsed_files, 0)
                self.assertEqual(warm.cached_files, 2)

                # Modify only a.py
                (ws / "a.py").write_text("def alpha() -> int:\n    return 42\n", encoding="utf-8")
                inc = engine.index_workspace()
                self.assertEqual(inc.reparsed_files, 1)
                self.assertEqual(inc.cached_files, 1)

                # Remove b.py
                (ws / "b.py").unlink()
                pruned = engine.index_workspace()
                self.assertEqual(pruned.removed_files, 1)
                self.assertEqual(pruned.total_files, 1)


if __name__ == "__main__":
    unittest.main()
