"""End-to-end tests for CLI subcommands and MCP stdio JSON-RPC 2.0 protocol."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from codegraph_mcp_lite.cli import main as cli_main
from codegraph_mcp_lite.demo_data import materialize_demo_workspace
from codegraph_mcp_lite.mcp_server import CodeGraphMCPServer


class TestCLIAndMCPServer(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> tuple[int, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(argv)
        return code, buf.getvalue()

    def test_cli_demo_and_benchmark(self) -> None:
        code, demo_out = self._run_cli(["demo"])
        self.assertEqual(code, 0)
        self.assertIn("Refactor Blast Radius for `LedgerStore.append_entry`", demo_out)
        self.assertIn("CheckoutWidget.submitOrder", demo_out)

        code_b, bench_json = self._run_cli(["benchmark", "--json"])
        self.assertEqual(code_b, 0)
        metrics = json.loads(bench_json)
        self.assertGreaterEqual(metrics["savings_pct"], 85.0)
        self.assertGreater(metrics["symbols"], 80)

    def test_cli_workflow_on_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            materialize_demo_workspace(ws)

            code, out = self._run_cli(["index", str(ws), "--json"])
            self.assertEqual(code, 0)
            idx_data = json.loads(out)
            self.assertEqual(idx_data["stats"]["total_files"], 10)

            code, out = self._run_cli([
                "adr", "add",
                "--root", str(ws),
                "--id", "ADR-010",
                "--title", "Strict Refund Audit",
                "--scope", "services/billing.py",
                "--decision", "Every refund must emit refund.issued event.",
                "--json",
            ])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["adr_id"], "ADR-010")

            code, out = self._run_cli(["impact", "issue_refund", "--root", str(ws), "--json"])
            self.assertEqual(code, 0)
            imp = json.loads(out)
            self.assertEqual(imp["target"]["qualified_name"], "BillingOrchestrator.issue_refund")
            self.assertIn("ADR-010", [a["adr_id"] for a in imp["governed_adrs"]])

            code, out = self._run_cli([
                "trace", "CheckoutWidget.submitOrder",
                "--to", "LedgerStore.append_entry",
                "--root", str(ws),
                "--json",
            ])
            self.assertEqual(code, 0)
            tr = json.loads(out)
            self.assertTrue(tr["reachable"])
            self.assertEqual(tr["hop_count"], 3)

    def test_mcp_server_in_process_and_stdio_framing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            materialize_demo_workspace(ws)
            srv = CodeGraphMCPServer(default_root=ws)

            init_resp = srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            assert init_resp is not None
            self.assertEqual(init_resp["result"]["serverInfo"]["name"], "codegraph-mcp-lite")

            tools_resp = srv.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            assert tools_resp is not None
            tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
            self.assertIn("analyze_impact", tool_names)
            self.assertIn("trace_call_path", tool_names)
            self.assertIn("manage_adr", tool_names)

            call_resp = srv.handle_request({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "search_symbols", "arguments": {"query": "/api/v1/checkout"}},
            })
            assert call_resp is not None
            self.assertFalse(call_resp["result"]["isError"])
            payload = json.loads(call_resp["result"]["content"][0]["text"])
            self.assertGreaterEqual(payload["count"], 1)
            self.assertEqual(payload["symbols"][0]["qualified_name"], "post_checkout_endpoint")

            # Verify real stdio subprocess with Content-Length framing
            project_root = Path(__file__).resolve().parent.parent
            env = os.environ.copy()
            env["PYTHONPATH"] = str(project_root / "src")
            req_bytes = json.dumps({"jsonrpc": "2.0", "id": 99, "method": "ping"}).encode("utf-8")
            framed = f"Content-Length: {len(req_bytes)}\r\n\r\n".encode("ascii") + req_bytes

            proc = subprocess.run(
                [sys.executable, "-m", "codegraph_mcp_lite.mcp_server", "--root", str(ws)],
                input=framed,
                capture_output=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertIn(b"Content-Length:", proc.stdout)
            self.assertIn(b'"id": 99', proc.stdout)


if __name__ == "__main__":
    unittest.main()
