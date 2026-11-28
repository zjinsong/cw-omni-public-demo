"""Run real HTTP requests through baseline, payment-delay fault, and recovery."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import time
import urllib.error
import urllib.request


def run(base_url, state_file, requests, align_minutes):
    previous = state_file.read_text() if state_file.exists() else None
    phases = []
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    routes = [('GET', '/api/cart'), ('GET', '/api/item'),
              ('POST', '/api/order'), ('POST', '/api/pay')]
    try:
        for name, mode in [('baseline', 'normal'), ('incident', 'incident'), ('recovery', 'normal')]:
            if align_minutes:
                minute = phases[-1]["minute"] + 60 if phases else (int(time.time()) // 60 + 1) * 60
                time.sleep(max(0, minute - time.time() + .05))
            else:
                minute = None
            state_file.parent.mkdir(parents=True, exist_ok=True)
            state_file.write_text(mode)
            started = time.time()
            responses = []
            for index in range(requests):
                method, route = routes[index % len(routes)]
                request = urllib.request.Request(base_url.rstrip('/') + route, method=method)
                try:
                    with client.open(request, timeout=5) as response:
                        body = json.load(response)
                except urllib.error.HTTPError as response:
                    body = json.load(response)
                responses.append(dict(body, route=route))
            ended = time.time()
            errors = sum(r['status'] >= 500 for r in responses)
            phase = {'phase': name, 'mode': mode, 'minute': minute,
                     'start': started, 'end': ended, 'requests': len(responses),
                     'errors': errors, 'error_rate': errors / len(responses),
                     'latency_sum_ms': sum(r['latency_ms'] for r in responses),
                     'responses': responses}
            phases.append(phase)
            print(json.dumps({k: v for k, v in phase.items() if k != 'responses'}), flush=True)
            if align_minutes:
                if ended >= minute + 60:
                    raise RuntimeError('Phase exceeded one minute; reduce --requests.')
                time.sleep(max(0, minute + 60 - time.time()))
    finally:
        if previous is None:
            state_file.unlink(missing_ok=True)
        else:
            state_file.write_text(previous)
    return {'created_at': datetime.now(timezone.utc).isoformat(),
            'base_url': base_url, 'phases': phases}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', default='http://127.0.0.1:3000')
    parser.add_argument('--state-file', type=Path, required=True)
    parser.add_argument('--requests', type=int, default=160)
    parser.add_argument('--align-minutes', action='store_true')
    parser.add_argument('--output', type=Path, default=Path('incident-result.json'))
    args = parser.parse_args()
    if args.requests < 4 or args.requests % 4:
        parser.error('--requests must be a positive multiple of four (at least 4).')
    result = run(args.url, args.state_file, args.requests, args.align_minutes)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2))
