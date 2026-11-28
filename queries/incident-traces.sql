SELECT traceId, spanId, name, status,
       CAST(durationNano AS DOUBLE) / 1000000 AS duration_ms
FROM "traces.default"
WHERE `@timestamp` BETWEEN NOW() - INTERVAL '30' MINUTE AND NOW()
  AND resource['attributes']['service.name'] = 'checkout'
  AND resource['attributes']['service.namespace'] = 'omni-demo'
  AND status['code'] = 'ERROR'
  AND durationNano IS NOT NULL
ORDER BY `@timestamp` DESC
LIMIT 20
