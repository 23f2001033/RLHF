"""Regression tests for the three findings described in FINDINGS.md."""

import asyncio
import http.server
import subprocess
import sys
import textwrap
import threading
import unittest
from pathlib import Path

from evaluation.benchmark_suite import GoldenBenchmarkSuite
from evaluation.statistical_gating import GateDecision, StatisticalReleaseGate
from ingestion.sources.crawler import SitemapCrawlerSource
from training.m3_sft.hf_worker import HuggingFaceLoRAWorker

ROOT = Path(__file__).resolve().parent.parent

# Runs in its own process because the bug freezes the whole event loop, timeouts included.
DEADLOCK_SCRIPT = textwrap.dedent(
    """
    import asyncio, sys, time
    sys.path[:0] = {path!r}
    import httpx
    from apps.server import create_app

    class Cache:
        def clear(self): pass

    class Orchestrator:
        active_model = anchor_model = "m"
        candidate_model = "candidate"
        model_version = 1
        semantic_cache = Cache()
        def process_query(self, query, **kwargs):
            time.sleep(0.5)
            return dict(query=query, response="ok", cached=False, similarity=0.0, evidence=[])

    async def main():
        transport = httpx.ASGITransport(app=create_app(orchestrator=Orchestrator()))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            query = asyncio.create_task(client.post("/query", json={{"query": "hi"}}))
            await asyncio.sleep(0.2)
            swaps = [client.post("{route}", json={{}}) for _ in range(60)]
            replies = await asyncio.gather(query, *swaps)
            assert all(r.status_code == 200 for r in replies)

    asyncio.run(main())
    """
)


class TestTop3Regressions(unittest.TestCase):
    def _swap_during_query(self, route: str) -> None:
        script = DEADLOCK_SCRIPT.format(path=[str(ROOT), *sys.path], route=route)
        subprocess.run([sys.executable, "-c", script], check=True, timeout=60, cwd=ROOT)

    def test_rollback_during_query_does_not_freeze_server(self):
        self._swap_during_query("/models/rollback")

    def test_promote_during_query_does_not_freeze_server(self):
        self._swap_during_query("/models/promote")

    def test_crawler_never_contacts_loopback(self):
        hits = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"<p>" + b"internal page text " * 20 + b"</p>")

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            for host in ("127.0.0.1", "localhost", "[::ffff:127.0.0.1]"):
                url = f"http://{host}:{server.server_port}/admin?x=python"
                self.assertEqual(asyncio.run(SitemapCrawlerSource().fetch(url)), [])
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(hits, [])

    def test_gate_rejects_model_that_pastes_the_context_back(self):
        suite = GoldenBenchmarkSuite.load_default_suite()
        score = HuggingFaceLoRAWorker._case_score
        pasted = {
            c.case_id: score(c, c.ground_truth_context + " " + " ".join(c.required_citations))
            for c in suite.cases
        }
        reference = {c.case_id: score(c, c.reference_answer) for c in suite.cases}
        gate = StatisticalReleaseGate(paired_delta_std=0.5, min_improvement_delta=0.3)
        report = gate.evaluate_gate(suite, candidate_scores=pasted, baseline_scores=reference)
        self.assertNotEqual(report.decision, GateDecision.PROCEED_DEPLOY)


if __name__ == "__main__":
    unittest.main()
