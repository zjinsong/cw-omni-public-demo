"""China CloudWatch telemetry bridge. Only this Lambda obtains Global credentials."""
import base64
import gzip
import hashlib
import json
import math
import os
import re
import time
import urllib.request
from pathlib import Path
from datetime import datetime, timezone

import boto3
from botocore import UNSIGNED
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.config import Config
from botocore.credentials import Credentials

REGION = os.environ.get('SOURCE_REGION', 'cn-northwest-1')
DEST = os.environ.get('DEST_REGION', 'us-east-1')
GROUP = os.environ.get('SOURCE_TRACE_LOG_GROUP','/omni/source/traces')
METRIC_GROUP = os.environ.get('SOURCE_OTLP_METRIC_LOG_GROUP', '/omni/source/otlp-metrics')
POLICY = json.loads(Path(__file__).with_name('telemetry-policy.json').read_text())
ROUTES = list(POLICY['routes'])
METRIC_NAMESPACE = os.environ.get('SOURCE_METRIC_NAMESPACE','CloudWatchOmni/Checkout')
TABLE = os.environ.get('STATE_TABLE', 'cloudwatch-omni-telemetry-state')
_credentials = None
_expiry = 0
NET = Config(connect_timeout=5, read_timeout=15, retries={'max_attempts':1})


def resource(owner, instance):
    return {'attributes': [{'key': k, 'value': {'stringValue': v}} for k, v in {
        'service.name': POLICY['service'], 'service.namespace': POLICY['namespace'],
        'deployment.environment.name': POLICY['environment'],
        'deployment.environment': POLICY['environment'], 'cloud.provider': 'aws',
        'cloud.platform': 'aws_ec2', 'cloud.account.id': owner,
        'cloud.region': REGION, 'host.id': instance,
        'cloud.resource_id': f'arn:aws-cn:ec2:{REGION}:{owner}:instance/{instance}',
    }.items()]}


def sanitize(document, owner, instance):
    """Rebuild OTLP; never copy arbitrary resource, event, link or status message."""
    if not isinstance(document,dict):
        raise ValueError('OTLP document must be an object')
    result = []
    for rs in document.get('resourceSpans', []):
        for scope in rs.get('scopeSpans', []):
            for span in scope.get('spans', []):
                if not re.fullmatch('[0-9a-f]{32}', span.get('traceId', '')) or int(span['traceId'], 16) == 0:
                    raise ValueError('invalid trace ID')
                if not re.fullmatch('[0-9a-f]{16}', span.get('spanId', '')) or int(span['spanId'], 16) == 0:
                    raise ValueError('invalid span ID')
                start, end = int(span['startTimeUnixNano']), int(span['endTimeUnixNano'])
                if not 0 < end-start <= 60_000_000_000 or abs(time.time_ns()-end) > 86400_000_000_000:
                    raise ValueError('invalid span time')
                attrs = {a['key']: a['value'] for a in span.get('attributes', [])}
                route = attrs.get('http.route', {}).get('stringValue')
                method = attrs.get('http.request.method', {}).get('stringValue')
                code = int(attrs.get('http.response.status_code', {}).get('intValue', 0))
                if route not in ROUTES or method != POLICY['routes'][route] or str(code) not in POLICY['status_codes']:
                    raise ValueError('unapproved request dimensions')
                result.append({'traceId': span['traceId'], 'spanId': span['spanId'],
                    'name': f'{method} {route}', 'kind': 2, 'startTimeUnixNano': str(start),
                    'endTimeUnixNano': str(end), 'status': {'code': 2 if code >= 500 else 1},
                    'attributes': [{'key': k, 'value': v} for k, v in {
                        'http.route': {'stringValue': route}, 'http.request.method': {'stringValue': method},
                        'http.response.status_code': {'intValue': str(code)}}.items()]})
    if not 1 <= len(result) <= 100:
        raise ValueError('invalid batch size')
    automatic = any(sc.get('scope', {}).get('name') == 'opentelemetry.instrumentation.flask'
        for rs in document.get('resourceSpans', []) for sc in rs.get('scopeSpans', []))
    return {'resourceSpans': [{'resource': resource(owner, instance), 'scopeSpans': [
        {'scope': {'name': 'opentelemetry.instrumentation.flask' if automatic else 'checkout.http'}, 'spans': result}]}]}


def sanitize_metrics(document, owner, instance):
    """Accept only automatic Flask HTTP duration histograms and bounded dimensions."""
    if not isinstance(document, dict):
        raise ValueError('OTLP document must be an object')
    clean = []
    for rs in document.get('resourceMetrics', []):
        for scope in rs.get('scopeMetrics', []):
            if scope.get('scope', {}).get('name') != 'opentelemetry.instrumentation.flask':
                continue
            for metric in scope.get('metrics', []):
                if metric.get('name') != 'http.server.request.duration' or metric.get('unit') != 's':
                    continue
                hist = metric.get('histogram', {})
                temporality = hist.get('aggregationTemporality')
                if temporality not in (1, 2):
                    raise ValueError('invalid metric temporality')
                points = []
                for point in hist.get('dataPoints', []):
                    attrs = {a['key']: a['value'] for a in point.get('attributes', [])}
                    route = attrs.get('http.route', {}).get('stringValue')
                    if route not in ROUTES:
                        continue  # health checks / unmatched routes are not approved business dimensions
                    method = attrs.get('http.request.method', {}).get('stringValue')
                    code = int(attrs.get('http.response.status_code', {}).get('intValue', 0))
                    if method != POLICY['routes'][route] or str(code) not in POLICY['status_codes']:
                        raise ValueError('unapproved metric dimensions')
                    start, end = int(point['startTimeUnixNano']), int(point['timeUnixNano'])
                    count = int(point['count'])
                    total = float(point.get('sum', 0))
                    bounds = [float(v) for v in point.get('explicitBounds', [])]
                    buckets = [int(v) for v in point.get('bucketCounts', [])]
                    if not (0 < start <= end and abs(time.time_ns() - end) < 86400_000_000_000
                        and 0 <= count <= 1_000_000_000 and math.isfinite(total) and 0 <= total <= count * 60
                        and len(bounds) <= 64 and all(math.isfinite(v) and v >= 0 for v in bounds)
                        and all(a < b for a, b in zip(bounds, bounds[1:]))
                        and len(buckets) == len(bounds) + 1 and all(v >= 0 for v in buckets)
                        and sum(buckets) == count):
                        raise ValueError('invalid histogram')
                    points.append({'startTimeUnixNano': str(start), 'timeUnixNano': str(end),
                        'count': str(count), 'sum': total, 'explicitBounds': bounds,
                        'bucketCounts': [str(v) for v in buckets],
                        'attributes': [{'key': k, 'value': v} for k, v in {
                            'http.route': {'stringValue': route},
                            'http.request.method': {'stringValue': method},
                            'http.response.status_code': {'intValue': str(code)}}.items()]})
                if len(points) > 100:
                    raise ValueError('metric batch too large')
                if points:
                    clean.append({'name': 'http.server.request.duration', 'unit': 's',
                        'histogram': {'aggregationTemporality': temporality, 'dataPoints': points}})
    if not 1 <= len(clean) <= 100:
        raise ValueError('no approved HTTP metrics')
    return {'resourceMetrics': [{'resource': resource(owner, instance), 'scopeMetrics': [{
        'scope': {'name': 'opentelemetry.instrumentation.flask'}, 'metrics': clean}]}]}


def credentials():
    global _credentials, _expiry
    if _credentials and time.time() < _expiry-300:
        return _credentials
    print('federation: source token')
    token = boto3.client('sts', region_name=REGION, config=NET).get_web_identity_token(
        Audience=[os.environ.get('AUDIENCE', 'omni-demo')], SigningAlgorithm='ES384', DurationSeconds=300)['WebIdentityToken']
    print('federation: target credentials')
    c = boto3.client('sts', region_name=DEST, config=NET.merge(Config(signature_version=UNSIGNED))).assume_role_with_web_identity(
        RoleArn=os.environ['DEST_ROLE_ARN'], RoleSessionName='omni-telemetry', WebIdentityToken=token)['Credentials']
    _credentials = Credentials(c['AccessKeyId'], c['SecretAccessKey'], c['SessionToken'])
    _expiry = c['Expiration'].timestamp()
    return _credentials


def send(payload, signal):
    service = 'xray' if signal == 'traces' else 'monitoring'
    url = f'https://{service}.{DEST}.amazonaws.com/v1/{signal}'
    data = json.dumps(payload, separators=(',', ':')).encode()
    request = AWSRequest(method='POST', url=url, data=data, headers={'Content-Type': 'application/json'})
    SigV4Auth(credentials(), service, DEST).add_auth(request)
    print('OTLP send',signal,len(data))
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=dict(request.headers)), timeout=15) as response:
            body = json.loads(response.read() or '{}')
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f'OTLP {signal} HTTP {exc.code}: {exc.read().decode(errors="replace")[:1000]}') from exc
    partial = body.get('partialSuccess', {})
    if int(partial.get('rejectedSpans', 0)) or int(partial.get('rejectedDataPoints', 0)) or partial.get('errorMessage'):
        raise RuntimeError(f'OTLP partial failure: {partial}')


def lambda_handler(event, context):
    if 'awslogs' not in event:
        return metrics(event)
    payload = json.loads(gzip.decompress(base64.b64decode(event['awslogs']['data'])))
    if payload.get('messageType') != 'DATA_MESSAGE':
        return {'skipped': True}
    owner, instance = payload.get('owner', ''), payload.get('logStream', '')
    group = payload.get('logGroup')
    if group not in (GROUP, METRIC_GROUP) or owner != os.environ['SOURCE_ACCOUNT'] or instance != os.environ['SOURCE_INSTANCE']:
        raise ValueError('unapproved source envelope')
    table = boto3.resource('dynamodb', region_name=REGION).Table(TABLE)
    sent = dropped = 0
    pending = []
    for item in payload['logEvents']:
        key = hashlib.sha256(f"{owner}/{group}/{instance}/{item['id']}".encode()).hexdigest()
        try:
            signal = 'metrics' if group == METRIC_GROUP else 'traces'
            sanitizer = sanitize_metrics if signal == 'metrics' else sanitize
            body = sanitizer(json.loads(item['message']), owner, instance)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            dropped += 1
            continue
        now = int(time.time())
        try:
            table.put_item(Item={'id': key, 'state': 'IN_FLIGHT', 'lease': now+120, 'expires': now+172800},
                ConditionExpression='attribute_not_exists(id) OR (#s <> :sent AND lease < :now)',
                ExpressionAttributeNames={'#s': 'state'}, ExpressionAttributeValues={':sent': 'SENT', ':now': now})
        except table.meta.client.exceptions.ConditionalCheckFailedException:
            existing = table.get_item(Key={'id': key}, ConsistentRead=True).get('Item', {})
            if existing.get('state') == 'SENT':
                continue
            raise RuntimeError('batch retry while event lease active')
        pending.append((key,body))
    for offset in range(0,len(pending),100):
        chunk = pending[offset:offset+100]
        root = 'resourceMetrics' if group == METRIC_GROUP else 'resourceSpans'
        combined = {root: [rs for _, body in chunk for rs in body[root]]}
        try:
            send(combined, 'metrics' if group == METRIC_GROUP else 'traces')
        except Exception:
            for key,_ in pending:
                table.update_item(Key={'id':key},UpdateExpression='SET lease = :zero',ExpressionAttributeValues={':zero':0})
            raise
        for key,_ in chunk:
            table.update_item(Key={'id': key}, UpdateExpression='SET #s = :s', ExpressionAttributeNames={'#s': 'state'}, ExpressionAttributeValues={':s': 'SENT'})
            sent += 1
    print(json.dumps({'signal': 'metrics' if group == METRIC_GROUP else 'traces', 'sent': sent, 'dropped': dropped}))
    return {'sent': sent, 'dropped': dropped}


def metrics(event):
    table = boto3.resource('dynamodb', region_name=REGION).Table(TABLE)
    now = int(time.time())
    try:
        table.put_item(Item={'id':'metrics-lock','lease':now+180},
            ConditionExpression='attribute_not_exists(id) OR lease < :now',
            ExpressionAttributeValues={':now':now})
    except table.meta.client.exceptions.ConditionalCheckFailedException:
        return {'skipped':'metric export already running'}
    try:
        return export_metrics(event)
    finally:
        table.update_item(Key={'id':'metrics-lock'},UpdateExpression='SET lease = :zero',ExpressionAttributeValues={':zero':0})


def export_metrics(event):
    """Forward finalized CloudWatch minute sums; one watermark, no sliding replay."""
    table = boto3.resource('dynamodb', region_name=REGION).Table(TABLE)
    row = table.get_item(Key={'id': 'metrics-watermark'}, ConsistentRead=True).get('Item', {})
    stop = int(time.time()//60)*60-180
    start = int(row.get('timestamp', stop-60))
    if start >= stop:
        return {'minutes': 0}
    stop = min(stop, start+600)
    cumulative = json.loads(row.get('cumulative','{}'))
    origin = int(row.get('origin',start))
    queries, identities = [], []
    for route in ROUTES:
        for code in POLICY['status_codes']:
            series = [('Calls','Sum',None), ('Duration','Sum',None), ('Duration','SampleCount',None)]
            series += [('DurationBucket','Sum',str(b)) for b in range(17)]
            for name, stat, bucket in series:
                dims = {'Service':POLICY['service'],'Route':route,'StatusCode':code}
                if bucket is not None:
                    dims['BucketIndex'] = bucket
                queries.append({'Id':f'm{len(queries)}', 'MetricStat':{'Metric':{
                    'Namespace':METRIC_NAMESPACE,'MetricName':name,
                    'Dimensions':[{'Name':k,'Value':v} for k,v in dims.items()]},'Period':60,'Stat':stat}})
                identities.append((route,code,name,stat,bucket))
    response = boto3.client('cloudwatch',region_name=REGION).get_metric_data(
        MetricDataQueries=queries, StartTime=datetime.fromtimestamp(start,timezone.utc),
        EndTime=datetime.fromtimestamp(stop,timezone.utc))
    if response.get('NextToken') or any(r['StatusCode'] != 'Complete' for r in response['MetricDataResults']):
        raise RuntimeError('incomplete China metric query')
    values = {}
    for r in response['MetricDataResults']:
        identity = identities[int(r['Id'][1:])]
        for ts,value in zip(r['Timestamps'],r['Values']):
            values[(int(ts.timestamp()),)+identity] = value
    calls, durations = [], []
    bounds = [.002,.004,.006,.008,.01,.05,.1,.2,.4,.8,1,1.4,2,5,10,15]
    for minute in range(start,stop,60):
        for route in ROUTES:
            for code in POLICY['status_codes']:
                count = values.get((minute,route,code,'Calls','Sum',None),0)
                if not count:
                    continue
                n = values.get((minute,route,code,'Duration','SampleCount',None),0)
                total = values.get((minute,route,code,'Duration','Sum',None),0)
                buckets = [int(values.get((minute,route,code,'DurationBucket','Sum',str(b)),0)) for b in range(17)]
                if n != count or sum(buckets) != count:
                    raise RuntimeError('China metric bucket not finalized; retry without advancing watermark')
                method = POLICY['routes'][route]
                attrs = {'span.name':method+' '+route,'span.kind':'SERVER',
                    'service.name':POLICY['service'],
                    'status.code':'ERROR' if int(code)>=500 else 'OK',
                    'http.route':route,'http.request.method':method,'aws.otel.span.metrics.schema':'v1'}
                attributes = [{'key':k,'value':{'stringValue':v}} for k,v in attrs.items()]
                attributes.append({'key':'http.response.status_code','value':{'intValue':code}})
                series_key = route+'|'+code
                previous = cumulative.get(series_key,{'count':0,'sum':0,'buckets':[0]*17})
                if not previous['count']:
                    baseline = {'attributes':attributes,'startTimeUnixNano':str(origin*10**9),
                        'timeUnixNano':str(minute*10**9)}
                    calls.append(dict(baseline,asDouble=0))
                    durations.append(dict(baseline,count='0',sum=0,explicitBounds=bounds,bucketCounts=['0']*17))
                running = {'count':previous['count']+count,'sum':previous['sum']+total/1000,
                    'buckets':[x+y for x,y in zip(previous['buckets'],buckets)]}
                cumulative[series_key] = running
                common = {'attributes':attributes,'startTimeUnixNano':str(origin*10**9),
                    'timeUnixNano':str((minute+60)*10**9)}
                calls.append(dict(common,asDouble=running['count']))
                durations.append(dict(common,count=str(int(running['count'])),sum=running['sum'],
                    explicitBounds=bounds,bucketCounts=[str(b) for b in running['buckets']]))
    if calls:
        payload = {'resourceMetrics':[{'resource':resource(os.environ['SOURCE_ACCOUNT'],os.environ['SOURCE_INSTANCE']),
            'scopeMetrics':[{'scope':{'name':'cloudwatch.plugin.otel.span_metrics','version':'1.0.0'},'metrics':[
                {'name':'traces.span.metrics.calls','unit':'{call}','sum':{
                    'aggregationTemporality':2,'isMonotonic':True,'dataPoints':calls}},
                {'name':'traces.span.metrics.duration','unit':'s','histogram':{
                    'aggregationTemporality':2,'dataPoints':durations}}]}]}]}
        pending_key = f'metrics-cumulative-v2-pending-{start}-{stop}'
        pending = table.get_item(Key={'id':pending_key},ConsistentRead=True).get('Item',{})
        if pending:
            payload = json.loads(pending['payload'])
            cumulative = json.loads(pending['cumulative'])
        else:
            table.put_item(Item={'id':pending_key,'payload':json.dumps(payload),'cumulative':json.dumps(cumulative),'expires':int(time.time())+172800})
        send(payload,'metrics')
    table.put_item(Item={'id':'metrics-watermark','timestamp':stop,'origin':origin,'cumulative':json.dumps(cumulative)})
    print(json.dumps({'signal':'metrics','points':len(calls),'start':start,'stop':stop}))
    return {'points':len(calls)}
