"""Request spans and durable China-only CloudWatch metrics queue."""
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
import bisect
from contextlib import closing

import boto3

TRACE_FILE = os.environ.get('OMNI_TRACE_FILE', '/var/log/omni-demo/traces.log')
QUEUE = os.environ.get('OMNI_METRIC_QUEUE', '/var/log/omni-demo/metrics.sqlite')
METRIC_NAMESPACE = os.environ.get('OMNI_METRIC_NAMESPACE','CloudWatchOmni/Checkout')
BOUNDS_MS = [2,4,6,8,10,50,100,200,400,800,1000,1400,2000,5000,10000,15000]


def record(rec, start_ns=None, end_ns=None):
    end = end_ns or time.time_ns()
    span = {'traceId': rec['trace_id'], 'spanId': uuid.uuid4().hex[:16],
        'name': rec['method']+' '+rec['route'], 'kind': 2,
        'startTimeUnixNano': str(start_ns or end-int(rec['latency_ms']*1_000_000)),
        'endTimeUnixNano': str(end), 'status': {'code': 2 if rec['status'] >= 500 else 1},
        'attributes': [{'key': k, 'value': v} for k,v in {
            'http.route': {'stringValue': rec['route']},
            'http.request.method': {'stringValue': rec['method']},
            'http.response.status_code': {'intValue': str(rec['status'])}}.items()]}
    document = {'resourceSpans': [{'resource': {'attributes': [
        {'key': k, 'value': {'stringValue': v}} for k,v in {
            'service.name':'checkout', 'service.namespace':'omni-demo',
            'deployment.environment.name':'demo', 'service.version':rec['version']}.items()]},
        'scopeSpans': [{'scope': {'name':'checkout.http'}, 'spans':[span]}]}]}
    with open(TRACE_FILE, 'a', encoding='utf-8') as f:
        f.write(json.dumps(document, separators=(',', ':'))+'\n')
    with closing(sqlite3.connect(QUEUE, timeout=10)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS metrics (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)')
        db.execute('INSERT INTO metrics(payload) VALUES (?)', (json.dumps({
            'time': end/1e9, 'route':rec['route'], 'status':rec['status'], 'latency':rec['latency_ms']}),))


def metric_data(rec):
    dims = [{'Name': k, 'Value': str(v)} for k,v in {
        'Service':'checkout', 'Route':rec['route'], 'StatusCode':rec['status']}.items()]
    common = {'Dimensions': dims, 'Timestamp': rec['time']}
    latency = rec['latency']
    return [dict(common, MetricName='Calls', Unit='Count', Value=1),
        dict(common, MetricName='Errors', Unit='Count', Value=int(rec['status'] >= 500)),
        dict(common, MetricName='Duration', Unit='Milliseconds', StatisticValues={
            'SampleCount':1, 'Sum':latency, 'Minimum':latency, 'Maximum':latency}),
        dict(common, MetricName='DurationBucket', Unit='Count', Value=1,
             Dimensions=dims+[{'Name':'BucketIndex','Value':str(bisect.bisect_left(BOUNDS_MS,latency))}])]


def worker():
    cw = boto3.client('cloudwatch', region_name=os.environ.get('AWS_DEFAULT_REGION','cn-northwest-1'))
    while True:
        try:
            with closing(sqlite3.connect(QUEUE, timeout=10)) as db, db:
                db.execute('CREATE TABLE IF NOT EXISTS metrics (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)')
                rows = db.execute('SELECT id,payload FROM metrics ORDER BY id LIMIT 100').fetchall()
            if rows:
                data = [item for _, payload in rows for item in metric_data(json.loads(payload))]
                cw.put_metric_data(Namespace=METRIC_NAMESPACE, MetricData=data)
                with closing(sqlite3.connect(QUEUE, timeout=10)) as db, db:
                    db.executemany('DELETE FROM metrics WHERE id=?', [(row[0],) for row in rows])
        except Exception:
            logging.exception('China metric export failed; retained local queue')
        time.sleep(10)


def start():
    if os.environ.get('OMNI_EXPORT_METRICS', '1') == '1':
        threading.Thread(target=worker, name='china-metric-export', daemon=True).start()
