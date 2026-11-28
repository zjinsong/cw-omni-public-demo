#!/usr/bin/env python3
"""Checkout HTTP demo. Actual requests generate correlated logs and spans."""
import json
import os
import socket
import sys
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import telemetry

LOG = os.environ.get('OMNI_DEMO_LOG', '/var/log/omni-demo/omni-demo.log')
STATE = os.environ.get('OMNI_DEMO_STATE', '/etc/omni-demo/state')
ROUTES = {'/api/cart':'GET', '/api/item':'GET', '/api/order':'POST', '/api/pay':'POST'}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.handle_request()

    def do_POST(self):
        self.handle_request()

    def handle_request(self):
        start = time.time_ns()
        path = urlsplit(self.path).path
        if path == '/':
            body = ('<!doctype html><meta charset="utf-8"><title>Checkout</title>'
                '<style>body{font:18px system-ui;max-width:760px;margin:60px auto;background:#101827;color:#eef4ff}'
                'button{padding:14px;margin:8px;background:#63d1c6;border:0;border-radius:8px;cursor:pointer}'
                'pre{white-space:pre-wrap}</style><h1>Checkout service</h1><p>HTTP requests → Logs · Traces · Metrics</p>'
                '<button onclick="call(\'/api/cart\',\'GET\')">View cart</button>'
                '<button onclick="call(\'/api/order\',\'POST\')">Create order</button>'
                '<button onclick="call(\'/api/pay\',\'POST\')">Pay</button><pre id="out"></pre>'
                '<script>async function call(p,m){let r=await fetch(p,{method:m});out.textContent=JSON.stringify(await r.json(),null,2)}</script>').encode()
            self.respond(200, body, 'text/html; charset=utf-8')
            return
        if path == '/health':
            self.respond(200, b'{"status":"ok"}', 'application/json')
            return
        if path not in ROUTES or self.command != ROUTES[path]:
            self.respond(404, b'{"error":"not found"}', 'application/json')
            return
        try:
            mode = Path(STATE).read_text().strip()
        except OSError:
            mode = 'normal'
        delayed = mode == 'incident' and path == '/api/pay'
        # Inject work delay, then evaluate the measured payment deadline.
        time.sleep(0.3 if delayed else 0.025)
        end = time.time_ns()
        latency_ms = (end-start)/1e6
        status = 502 if path == '/api/pay' and latency_ms > 200 else 200
        trace_id = uuid.uuid4().hex
        rec = {'ts':datetime.now(timezone.utc).isoformat(timespec='milliseconds'),
            'service':'checkout','method':self.command,'route':path,'status':status,
            'latency_ms':round(latency_ms,3),'trace_id':trace_id,
            'host':socket.gethostname(),'version':'v2.5.0','event':'http_request',
            'error_code':'PAYMENT_DEADLINE_EXCEEDED' if status>=500 else '',
            'level':'ERROR' if status>=500 else 'INFO',
            'msg':('payment processing exceeded timeout_budget_ms=200; '
                   + ('fault_mode=controlled_delay' if delayed else 'fault_mode=normal'))
                  if status>=500 else 'request completed; fault_mode='+('controlled_delay' if delayed else 'normal')}
        with open(LOG, 'a', encoding='utf-8') as f:
            f.write(json.dumps(rec,separators=(',',':'))+'\n')
        try:
            telemetry.record(rec, start_ns=start, end_ns=end)
        except Exception as exc:
            print(f'telemetry recording failed: {exc}', file=sys.stderr, flush=True)
        self.respond(status, json.dumps({'service':'checkout','status':status,'trace_id':trace_id,
            'latency_ms':rec['latency_ms'],'error_code':rec['error_code']}).encode(), 'application/json')

    def respond(self, status, body, content_type):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == '__main__':
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    telemetry.start()
    ThreadingHTTPServer((os.environ.get('BIND','127.0.0.1'),int(os.environ.get('PORT','3000'))),Handler).serve_forever()
