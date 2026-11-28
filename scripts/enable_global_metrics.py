"""Enable the Global metrics setup used by this Omni demo; retain a running setup."""
import argparse
import json
from pathlib import Path
import boto3

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--profile', default='target-global')
parser.add_argument('--region', default='us-east-1')
args = parser.parse_args()
client = boto3.Session(profile_name=args.profile, region_name=args.region).client('cloudwatch')
before = client.get_otel_enrichment()
backup = Path(__file__).resolve().parents[1] / 'build' / 'otel-enrichment-before.json'
backup.parent.mkdir(parents=True, exist_ok=True)
backup.write_text(json.dumps(before, indent=2, default=str))
if before.get('Status') == 'Running':
    print('OTel enrichment is already Running; existing filters retained.')
else:
    config = {
        'IncludeFilters': before.get('IncludeFilters') or [
            {'Namespace': 'AWS/EC2', 'MetricNames': ['CPUUtilization']}],
        'EnableTagEnrichment': before.get('EnableTagEnrichment', False),
    }
    if before.get('ExcludeFilters'):
        config['ExcludeFilters'] = before['ExcludeFilters']
    client.start_otel_enrichment(**config)
    print('OTel enrichment started. Verify Running before Services acceptance.')
