SELECT traceId, spanId, name, status, durationNano
FROM "traces.default"
WHERE `@timestamp` BETWEEN NOW() - INTERVAL '15' MINUTE AND NOW()
  AND resource['attributes']['service.name'] = 'checkout'
ORDER BY `@timestamp` DESC
LIMIT 100
