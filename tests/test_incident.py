"""Exercise actual HTTP deadline failure, telemetry correlation, and recovery."""
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'examples/checkout'))
spec = importlib.util.spec_from_file_location('incident_web', ROOT / 'examples/checkout/web_service.py')
web = importlib.util.module_from_spec(spec)
spec.loader.exec_module(web)


class IncidentTest(unittest.TestCase):
    def test_deadline_failure_and_recovery_share_trace_ids_with_logs(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            state = root / 'state'
            state.write_text('normal')
            with patch.object(web, 'LOG', str(root / 'access.log')), \
                 patch.object(web, 'STATE', str(state)), \
                 patch.object(web.telemetry, 'TRACE_FILE', str(root / 'traces.log')), \
                 patch.object(web.telemetry, 'QUEUE', str(root / 'metrics.sqlite')):
                server = web.ThreadingHTTPServer(('127.0.0.1', 0), web.Handler)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                results = []
                try:
                    for mode in ['normal', 'incident', 'normal']:
                        state.write_text(mode)
                        request = urllib.request.Request(f'http://127.0.0.1:{server.server_port}/api/pay', method='POST')
                        try:
                            with client.open(request, timeout=5) as response:
                                results.append(json.load(response))
                        except urllib.error.HTTPError as response:
                            results.append(json.load(response))
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join()
            logs = [json.loads(line) for line in (root / 'access.log').read_text().splitlines()]
            documents = [json.loads(line) for line in (root / 'traces.log').read_text().splitlines()]
            spans = [d['resourceSpans'][0]['scopeSpans'][0]['spans'][0] for d in documents]
            self.assertEqual([r['status'] for r in results], [200, 502, 200])
            self.assertEqual(results[1]['error_code'], 'PAYMENT_DEADLINE_EXCEEDED')
            self.assertGreater(results[1]['latency_ms'], 200)
            self.assertIn('timeout_budget_ms=200', logs[1]['msg'])
            self.assertEqual({r['version'] for r in logs}, {'v2.5.0'})
            self.assertEqual([r['trace_id'] for r in results], [r['trace_id'] for r in logs])
            self.assertEqual([r['trace_id'] for r in results], [s['traceId'] for s in spans])
            self.assertEqual([s['status']['code'] for s in spans], [1, 2, 1])


if __name__ == '__main__':
    unittest.main()
