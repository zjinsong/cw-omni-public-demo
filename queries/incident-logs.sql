SELECT ts, route, status, latency_ms, error_code, msg, trace_id, version
FROM "logs.default"
WHERE `@timestamp` BETWEEN NOW() - INTERVAL '30' MINUTE AND NOW()
  AND service = 'checkout'
  AND error_code = 'PAYMENT_DEADLINE_EXCEEDED'
ORDER BY `@timestamp` DESC
LIMIT 20
