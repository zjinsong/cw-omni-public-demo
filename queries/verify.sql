SELECT `@timestamp`, service, route, status, trace_id, resource
FROM "logs.default"
WHERE `@timestamp` BETWEEN NOW() - INTERVAL '15' MINUTE AND NOW()
  AND resource['cloud.provider'] = 'aws'
ORDER BY `@timestamp` DESC
LIMIT 20
