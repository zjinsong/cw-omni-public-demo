"""Checkout routes. ADOT instruments Flask; no application-created spans or metrics."""
import json
import os
import socket
import time
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, jsonify, request
from opentelemetry import trace

app = Flask(__name__)
ROUTES = {'/api/cart': 'GET', '/api/item': 'GET', '/api/order': 'POST', '/api/pay': 'POST'}
LOG = Path(os.environ.get('OMNI_DEMO_LOG', '/var/log/omni-demo/omni-demo.log'))
STATE = Path(os.environ.get('OMNI_DEMO_STATE', '/etc/omni-demo/state'))


@app.get('/health')
def health():
    return jsonify(status='ok')


@app.get('/')
def index():
    return '''<!doctype html><meta charset="utf-8"><title>Checkout</title>
<style>body{font:18px system-ui;max-width:760px;margin:60px auto;background:#101827;color:#eef4ff}
button{padding:14px;margin:8px;background:#63d1c6;border:0;border-radius:8px;cursor:pointer}
pre{white-space:pre-wrap}</style><h1>Checkout service</h1><p>ADOT automatic Logs · Traces · Metrics correlation</p>
<button onclick="call('/api/cart','GET')">View cart</button>
<button onclick="call('/api/order','POST')">Create order</button>
<button onclick="call('/api/pay','POST')">Pay</button><pre id="out"></pre>
<script>async function call(p,m){let r=await fetch(p,{method:m});out.textContent=JSON.stringify(await r.json(),null,2)}</script>'''


def checkout():
    start = time.perf_counter_ns()
    try:
        mode = STATE.read_text().strip()
    except OSError:
        mode = 'normal'
    delayed = mode == 'incident' and request.path == '/api/pay'
    time.sleep(0.3 if delayed else 0.025)
    duration = (time.perf_counter_ns() - start) / 1e6
    status = 502 if request.path == '/api/pay' and duration > 200 else 200
    # Read the automatically-created server span only to correlate the business log.
    context = trace.get_current_span().get_span_context()
    trace_id = format(context.trace_id, '032x')
    rec = dict(ts=datetime.now(timezone.utc).isoformat(timespec='milliseconds'),
        service='checkout', method=request.method, route=request.path, status=status,
        latency_ms=round(duration, 3), trace_id=trace_id, host=socket.gethostname(),
        version='v2.6.0-adot', event='http_request',
        error_code='PAYMENT_DEADLINE_EXCEEDED' if status >= 500 else '',
        level='ERROR' if status >= 500 else 'INFO',
        msg=('payment processing exceeded timeout_budget_ms=200; ' if status >= 500 else 'request completed; ')
            + 'fault_mode=' + ('controlled_delay' if delayed else 'normal'))
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(rec, separators=(',', ':')) + '\n')
    return jsonify(service='checkout', status=status, trace_id=trace_id,
                   latency_ms=rec['latency_ms'], error_code=rec['error_code']), status


for path, method in ROUTES.items():
    app.add_url_rule(path, endpoint=path, view_func=checkout, methods=[method])


if __name__ == '__main__':
    app.run(host=os.environ.get('BIND', '127.0.0.1'), port=int(os.environ.get('PORT', '3300')),
            threaded=True, use_reloader=False)
