#!/usr/bin/env bash
# Run on the source Linux EC2. Requires an installed CloudWatch Agent.
set -euo pipefail
LOG_FILE="${1:?usage: bash configure-ec2.sh /absolute/path/app.jsonl [/aaa/omni/ec2]}"
LOG_GROUP="${2:-/aaa/omni/ec2}"
CTL=/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl
[[ "$LOG_FILE" = /* && -f "$LOG_FILE" ]] || { echo "Source log file must exist and use an absolute path" >&2; exit 1; }
[[ -x "$CTL" ]] || { echo "Install CloudWatch Agent first; see README step 5" >&2; exit 1; }
CONFIG=$(mktemp /tmp/aaa-omni-agent.XXXXXX.json)
trap 'rm -f "$CONFIG"' EXIT
python3 - "$LOG_FILE" "$LOG_GROUP" "$CONFIG" <<'PY'
import json,sys
path,group,out=sys.argv[1:]
with open(out,'w') as f:
    json.dump({'logs':{'logs_collected':{'files':{'collect_list':[{
        'file_path':path,'log_group_name':group,'log_stream_name':'{instance_id}'
    }]}}}},f)
PY
sudo install -m 0644 "$CONFIG" /opt/aws/amazon-cloudwatch-agent/etc/aaa-omni.json
sudo "$CTL" -a append-config -m ec2 -s -c file:/opt/aws/amazon-cloudwatch-agent/etc/aaa-omni.json
sudo "$CTL" -a status
