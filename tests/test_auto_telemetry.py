"""Regression tests for the cross-partition SDK histogram allowlist."""
import copy
import importlib.util
import json
import time
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location('auto_bridge', Path(__file__).resolve().parents[1] / 'lambda/telemetry.py')
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


def payload():
    now = time.time_ns()
    return {'resourceMetrics': [{'resource': {'attributes': [
        {'key': 'cloud.account.id', 'value': {'stringValue': 'forged'}}]}, 'scopeMetrics': [{
        'scope': {'name': 'opentelemetry.instrumentation.flask'}, 'metrics': [{
            'name': 'http.server.request.duration', 'unit': 's', 'histogram': {
                'aggregationTemporality': 2, 'dataPoints': [{
                    'startTimeUnixNano': str(now - 1_000_000_000), 'timeUnixNano': str(now),
                    'count': '2', 'sum': 0.35, 'explicitBounds': [0.05, 0.5],
                    'bucketCounts': ['1', '1', '0'], 'attributes': [
                        {'key': 'http.route', 'value': {'stringValue': '/api/pay'}},
                        {'key': 'http.request.method', 'value': {'stringValue': 'POST'}},
                        {'key': 'http.response.status_code', 'value': {'intValue': '502'}},
                        {'key': 'user.email', 'value': {'stringValue': 'private@example.com'}}],
                    'exemplars': [{'traceId': 'secret'}]}]}}]}]}]}


def histogram(doc):
    return doc['resourceMetrics'][0]['scopeMetrics'][0]['metrics'][0]['histogram']


class AutomaticMetricTests(unittest.TestCase):
    def test_histogram_keeps_counts_and_rebuilds_identity(self):
        for temporality in (1, 2):
            doc = payload()
            histogram(doc)['aggregationTemporality'] = temporality
            result = bridge.sanitize_metrics(doc, '123456789012', 'i-' + 'a' * 17)
            h = histogram(result)
            self.assertEqual(h['aggregationTemporality'], temporality)
            self.assertEqual(h['dataPoints'][0]['bucketCounts'], ['1', '1', '0'])
            self.assertEqual(h['dataPoints'][0]['sum'], .35)
            self.assertNotIn('private@example.com', json.dumps(result))
            self.assertNotIn('forged', json.dumps(result))
            self.assertNotIn('secret', json.dumps(result))
            self.assertIn('123456789012', json.dumps(result))

    def test_reject_corrupt_numeric_or_temporal_data(self):
        for change in [
            {'count': '3'}, {'sum': float('nan')}, {'sum': float('inf')},
            {'sum': -1}, {'bucketCounts': ['1', '-1', '2']},
            {'explicitBounds': [.5, .05]}, {'explicitBounds': [float('nan'), .5]},
            {'timeUnixNano': str(time.time_ns() - 2 * 86400 * 1_000_000_000)},
        ]:
            with self.subTest(change=change):
                doc = payload()
                histogram(doc)['dataPoints'][0].update(change)
                with self.assertRaises(ValueError):
                    bridge.sanitize_metrics(doc, '123456789012', 'i-' + 'a' * 17)

    def test_reject_unknown_service_dimensions_and_scope(self):
        for key, value in [('http.route', '/admin'), ('http.request.method', 'GET'),
                           ('http.response.status_code', '403')]:
            doc = payload()
            for attr in histogram(doc)['dataPoints'][0]['attributes']:
                if attr['key'] == key:
                    attr['value'] = {'intValue' if key.endswith('status_code') else 'stringValue': value}
            with self.assertRaises(ValueError):
                bridge.sanitize_metrics(doc, '123456789012', 'i-' + 'a' * 17)
        doc = payload()
        doc['resourceMetrics'][0]['scopeMetrics'][0]['scope']['name'] = 'unapproved'
        with self.assertRaises(ValueError):
            bridge.sanitize_metrics(doc, '123456789012', 'i-' + 'a' * 17)


if __name__ == '__main__':
    unittest.main()
