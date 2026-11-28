import importlib.util
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch, Mock
from datetime import datetime, timezone

ROOT=Path(__file__).resolve().parents[1]
def module(path,name):
    spec=importlib.util.spec_from_file_location(name,path)
    mod=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod
bridge=module(ROOT/'lambda/telemetry.py','bridge')
producer=module(ROOT/'examples/checkout/telemetry.py','producer')

class TelemetryTest(unittest.TestCase):
    def test_actual_times_ids_red_and_allowlist(self):
        with tempfile.TemporaryDirectory() as folder:
            rec={'trace_id':'1'*32,'method':'POST','route':'/api/pay','status':502,'latency_ms':301.2,'version':'v2'}
            end=time.time_ns(); start=end-301_200_000
            with patch.object(producer,'TRACE_FILE',str(Path(folder)/'trace')),patch.object(producer,'QUEUE',str(Path(folder)/'queue')):
                producer.record(rec,start_ns=start,end_ns=end)
                document=json.loads((Path(folder)/'trace').read_text())
            span=document['resourceSpans'][0]['scopeSpans'][0]['spans'][0]
            span['attributes'].append({'key':'http.request.header.authorization','value':{'stringValue':'secret'}})
            span['attributes'].append({'key':'aws.otel.span.metrics.schema','value':{'stringValue':'v1'}})
            document['resourceSpans'][0]['resource']['attributes'].append({'key':'cloud.account.id','value':{'stringValue':'forged'}})
            result=bridge.sanitize(document,'123456789012','i-'+'a'*17)
            clean=result['resourceSpans'][0]['scopeSpans'][0]['spans'][0]
            self.assertEqual(clean['traceId'],rec['trace_id'])
            self.assertEqual(int(clean['endTimeUnixNano'])-int(clean['startTimeUnixNano']),301_200_000)
            self.assertEqual(clean['status']['code'],2)
            self.assertNotIn('aws.otel.span.metrics.schema', {a['key'] for a in clean['attributes']})
            self.assertNotIn('secret',json.dumps(result)); self.assertNotIn('forged',json.dumps(result))
            data=producer.metric_data({'time':end/1e9,'route':'/api/pay','status':502,'latency':301.2})
            self.assertEqual([d.get('Value') for d in data[:2]],[1,1])
            self.assertEqual(data[2]['StatisticValues']['Sum'],301.2)
            self.assertEqual(data[3]['Dimensions'][-1]['Value'],'8')
            span['traceId']='0'*32
            with self.assertRaises(ValueError): bridge.sanitize(document,'123456789012','i-'+'a'*17)

    def test_reject_unknown_route_and_stale_span(self):
        with self.assertRaises(ValueError): bridge.sanitize({'resourceSpans':[]},'123','i-x')

    def test_cloudwatch_stats_become_persistent_cumulative_histogram(self):
        minute=1795858380
        table=Mock()
        table.get_item.side_effect=[{'Item':{'timestamp':minute}},{}]
        def read(**kwargs):
            results=[]
            for q in kwargs['MetricDataQueries']:
                m=q['MetricStat']; dims={d['Name']:d['Value'] for d in m['Metric']['Dimensions']}
                value=None
                if dims['Route']=='/api/cart' and dims['StatusCode']=='200':
                    name=m['Metric']['MetricName']
                    if name=='Calls': value=100
                    if name=='Duration': value=2500 if m['Stat']=='Sum' else 100
                    if name=='DurationBucket' and dims['BucketIndex']=='5': value=100
                results.append({'Id':q['Id'],'StatusCode':'Complete','Timestamps':[datetime.fromtimestamp(minute,timezone.utc)] if value is not None else [],'Values':[value] if value is not None else []})
            return {'MetricDataResults':results}
        cw=Mock(); cw.get_metric_data.side_effect=read
        with patch.object(bridge.boto3,'resource') as db,patch.object(bridge.boto3,'client',return_value=cw),patch.object(bridge.time,'time',return_value=minute+240),patch.object(bridge,'send') as send,patch.dict(os.environ,{'SOURCE_ACCOUNT':'123456789012','SOURCE_INSTANCE':'i-'+'a'*17}):
            db.return_value.Table.return_value=table
            bridge.export_metrics({})
        metrics=send.call_args.args[0]['resourceMetrics'][0]['scopeMetrics'][0]['metrics']
        self.assertEqual(metrics[0]['sum']['aggregationTemporality'],2)
        self.assertEqual([p['asDouble'] for p in metrics[0]['sum']['dataPoints']],[0,100])
        hist=metrics[1]['histogram']['dataPoints'][-1]
        self.assertEqual((hist['count'],hist['sum']),('100',2.5))
        self.assertEqual(sum(map(int,hist['bucketCounts'])),100)
        watermark=table.put_item.call_args.kwargs['Item']
        self.assertEqual(json.loads(watermark['cumulative'])['/api/cart|200']['count'],100)

if __name__=='__main__': unittest.main()
