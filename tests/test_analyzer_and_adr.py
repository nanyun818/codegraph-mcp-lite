"""Unit tests for cross-file blast-radius analysis, shortest call tracing, cycle detection, and ADRs."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from codegraph_mcp_lite.analyzer import CodeGraphEngine
from codegraph_mcp_lite.demo_data import materialize_demo_workspace, seed_demo_adrs


class TestAnalyzerAndADR(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name)
        materialize_demo_workspace(self.ws)
        self.engine = CodeGraphEngine(self.ws)
        seed_demo_adrs(self.engine)
        self.engine.index_workspace()

    def tearDown(self) -> None:
        self.engine.close()
        self._tmp.cleanup()

    def test_cross_stack_blast_radius_and_adr_guardrails(self) -> None:
        report = self.engine.analyze_impact("LedgerStore.append_entry", max_depth=5)
        self.assertEqual(report.target.qualified_name, "LedgerStore.append_entry")
        self.assertIn(report.risk_level, {"HIGH", "CRITICAL"})
        self.assertGreaterEqual(report.risk_score, 55)

        direct_names = {c["qualified_name"] for c in report.direct_callers}
        self.assertIn("BillingOrchestrator.process_checkout", direct_names)
        self.assertIn("BillingOrchestrator.issue_refund", direct_names)

        trans_names = {c["qualified_name"] for c in report.transitive_callers}
        self.assertIn("post_checkout_endpoint", trans_names)
        self.assertIn("CheckoutWidget.submitOrder", trans_names)
        self.assertIn("CheckoutWidget.requestOrderRefund", trans_names)
        self.assertNotIn("<module>", trans_names)

        routes = {r["route"] for r in report.exposed_routes}
        self.assertIn("POST /api/v1/checkout", routes)
        self.assertIn("POST /api/v1/refund", routes)

        tests = {t["test_symbol"] for t in report.covering_tests}
        self.assertIn("test_end_to_end_checkout_creates_ledger_entry", tests)

        adrs = {a["adr_id"] for a in report.governed_adrs}
        self.assertIn("ADR-001", adrs)

    def test_polymorphic_override_impact_propagates_to_base_callers(self) -> None:
        # BillingOrchestrator calls `self.gateway.authorize_capture` typed as `BasePaymentGateway`,
        # while `StripeGateway.authorize_capture` overrides it.
        report = self.engine.analyze_impact("StripeGateway.authorize_capture", max_depth=3)
        all_dependents = {
            c["qualified_name"] for c in (report.direct_callers + report.transitive_callers)
        }
        self.assertIn("BillingOrchestrator.process_checkout", all_dependents)

    def test_shortest_cross_stack_call_path_ts_to_python_crypto(self) -> None:
        trace = self.engine.trace_call_path(
            "CheckoutWidget.submitOrder",
            to_symbol="verify_hmac_signature",
        )
        self.assertTrue(trace["reachable"])
        hop_names = [h["qualified_name"] for h in trace["path"]]
        self.assertEqual(
            hop_names,
            [
                "CheckoutWidget.submitOrder",
                "post_checkout_endpoint",
                "BillingOrchestrator.process_checkout",
                "AuthGuard.require_principal",
                "verify_hmac_signature",
            ],
        )

    def test_tarjan_detects_circular_imports_and_call_cycles(self) -> None:
        cycles = self.engine.detect_cycles()
        mod_cycles = [set(c) for c in cycles["module_import_cycles"]]
        self.assertIn({"plugins/audit_hook.py", "plugins/event_bus.py"}, mod_cycles)

        call_cycles = [set(c) for c in cycles["symbol_call_cycles"]]
        self.assertIn(
            {
                "plugins/audit_hook.py::record_compliance_trail",
                "plugins/event_bus.py::publish_domain_event",
            },
            call_cycles,
        )

    def test_hotspots_and_mermaid_export(self) -> None:
        hotspots = self.engine.find_hotspots(top_k=5)
        self.assertEqual(len(hotspots), 5)
        self.assertGreater(hotspots[0]["hotspot_score"], 0)

        mmd_mod = self.engine.export_mermaid(mode="modules")
        self.assertTrue(mmd_mod.startswith("flowchart LR"))
        self.assertIn("web/checkout_widget.ts", mmd_mod)
        self.assertIn("api/routes.py", mmd_mod)

        mmd_focus = self.engine.export_mermaid(focus="BillingOrchestrator.process_checkout")
        self.assertIn("BillingOrchestrator.process_checkout", mmd_focus)


if __name__ == "__main__":
    unittest.main()
