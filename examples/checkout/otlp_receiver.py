"""Loopback OTLP/HTTP protobuf spool for the China Logs -> Lambda bridge.

This is a small protocol adapter, not an OpenTelemetry Collector distribution.
CloudWatch Agent tails the durable JSONL files; only Lambda exports to Global.
"""
import gzip
import base64
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from google.protobuf.json_format import MessageToDict, ParseDict
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest

LOCK = threading.Lock()
PATHS = {'traces': Path(os.environ.get('OMNI_TRACE_FILE', '/var/log/omni-demo/traces.log')),
         'metrics': Path(os.environ.get('OMNI_OTLP_METRIC_FILE', '/var/log/omni-demo/otlp-metrics.log'))}


def documents(document, signal):
    """Bound each CloudWatch log event to one span or one SDK metric."""
    root, scopes, items = ('resourceSpans', 'scopeSpans', 'spans') if signal == 'traces' else (
        'resourceMetrics', 'scopeMetrics', 'metrics')
    for resource in document.get(root, []):
        for scope in resource.get(scopes, []):
            for item in scope.get(items, []):
                if signal == 'metrics' and (scope.get('scope', {}).get('name') !=
                    'opentelemetry.instrumentation.flask' or item.get('name') != 'http.server.request.duration'):
                    continue
                if signal == 'traces':
                    # Protobuf JSON uses base64 bytes; OTLP JSON specifically requires hex IDs.
                    for key in ('traceId', 'spanId', 'parentSpanId'):
                        if key in item:
                            item[key] = base64.b64decode(item[key], validate=True).hex()
                yield {root: [{'resource': resource.get('resource', {}), scopes: [
                    {'scope': scope.get('scope', {}), items: [item]}]}]}


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        signal = {'/v1/traces': 'traces', '/v1/metrics': 'metrics'}.get(self.path)
        if not signal:
            self.send_error(404)
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 2_000_000:
                raise ValueError('invalid payload size')
            body = self.rfile.read(length)
            if self.headers.get('Content-Encoding') == 'gzip':
                body = gzip.decompress(body)
            if len(body) > 4_000_000:
                raise ValueError('expanded payload too large')
            message = ExportTraceServiceRequest() if signal == 'traces' else ExportMetricsServiceRequest()
            is_json = self.headers.get('Content-Type', '').split(';')[0] == 'application/json'
            if is_json:
                ParseDict(json.loads(body), message)
            else:
                message.ParseFromString(body)
            doc = MessageToDict(message, use_integers_for_enums=True)
            lines = [json.dumps(d, separators=(',', ':')) for d in documents(doc, signal)]
            if any(len(line.encode()) > 240_000 for line in lines):
                raise ValueError('log event too large')
            path = PATHS[signal]
            path.parent.mkdir(parents=True, exist_ok=True)
            with LOCK, path.open('a', encoding='utf-8') as stream:
                for line in lines:
                    stream.write(line + '\n')
                stream.flush()
                os.fsync(stream.fileno())
            self.send_response(200)
            self.send_header('Content-Type', 'application/json' if is_json else 'application/x-protobuf')
            result = b'{}' if is_json else b''
            self.send_header('Content-Length', str(len(result)))
            self.end_headers()
            self.wfile.write(result)
        except Exception as exc:
            self.send_error(400, type(exc).__name__)

    def log_message(self, *args):
        pass


if __name__ == '__main__':
    ThreadingHTTPServer(('127.0.0.1', int(os.environ.get('OTLP_PORT', '4318'))), Handler).serve_forever()
